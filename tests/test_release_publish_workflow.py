"""Tests for the wiring in .github/workflows/release-publish.yml.

The gate that decides whether an unattended run releases lives in shell scripts
with their own suites. What this file covers is the YAML connecting those
scripts' verdict to the publishing job, because that connection is where the
gate can be removed without any other test going red.

Three expressions carry it, and each fails quietly if it is dropped:

  - `needs.evaluate-schedule.outputs.should_release == 'true'` on the publish
    job. Lose it and every scheduled run publishes.
  - the `outputs:` mapping on the gate job. Lose it and `should_release` reads
    as empty, which is falsy, so nothing ever publishes — the harmless
    direction, but still silent.
  - the `TARGET_COMMIT` fallback to the gate's `release_commit`. Lose it and a
    scheduled run still publishes, just from whatever calculate_next_version.sh
    auto-resolves on its own. The two read the same tag family, so nothing would
    look wrong — until a candidate is promoted between the gate job and the
    publish job, and the release goes out at a commit nothing gated.

The cron trigger is decoupled: release-publish.yml is strictly dispatch-only so that quiet
ticks with nothing to release produce no workflow run at all. The daily cron ("17 6 * * *")
lives on .github/workflows/release-scheduler.yml, which evaluates candidate eligibility
and dispatches release-publish.yml only when work is required.
"""

import pathlib
import unittest

import yaml

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "release-publish.yml"

_GATE_JOB = "evaluate-schedule"
_PUBLISH_JOB = "publish-release"
_FORK_GUARD = "github.repository == 'gke-labs/kube-agents'"
# The sign-in to the Artifact Registry repositories the job reads or writes.
# It comes before the eligibility check, which is the first read, and
# publishes nothing.
_ARTIFACT_REGISTRY_AUTH_STEP = "Authenticate to Google Cloud for the Artifact Registry repositories"
_ARTIFACT_REGISTRY_HOSTS_STEP = "Resolve the Artifact Registry hosts"
_CANDIDATE_LOGIN_STEP = "Log in to the candidate registry"
_ADDITIONAL_LOGIN_STEP = "Log in to the additional release registry"
_ARTIFACT_REGISTRY_LOGIN_STEPS = (
    _ARTIFACT_REGISTRY_HOSTS_STEP,
    _ARTIFACT_REGISTRY_AUTH_STEP,
    _CANDIDATE_LOGIN_STEP,
    _ADDITIONAL_LOGIN_STEP,
)
_HOSTS_SCRIPT = "./scripts/release/resolve_artifact_registry_hosts.sh"
_CANDIDATE_HOST = "steps.artifact-registry-hosts.outputs.candidate"
_ADDITIONAL_HOST = "steps.artifact-registry-hosts.outputs.additional"
_ACCESS_TOKEN = "${{ steps.artifact-registry-auth.outputs.access_token }}"


def _load():
    # PyYAML resolves a bare `on:` key to the boolean True (YAML 1.1), which is
    # why this is not spelled workflow["on"].
    return yaml.safe_load(_WORKFLOW.read_text())


class ReleasePublishWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.workflow = _load()
        self.jobs = self.workflow["jobs"]
        self.triggers = self.workflow[True]

    def test_workflow_dispatch_is_the_way_in(self):
        self.assertIn("workflow_dispatch", self.triggers)

    def test_the_schedule_gate_input_offers_the_three_modes(self):
        """dry-run is how the cron's verdict is read without waiting for the cron."""
        gate_input = self.triggers["workflow_dispatch"]["inputs"]["schedule_gate"]
        self.assertEqual(gate_input["default"], "bypass")
        self.assertEqual(sorted(gate_input["options"]), ["bypass", "dry-run", "evaluate"])

    def test_release_scheduler_cron_is_daily_after_the_nightly_promotion(self):
        """The cron is the cadence — there is no rate limiter inside the resolver.

        Nothing in resolve_scheduled_release.sh rations releases by elapsed time,
        which is deliberate: the cron on release-scheduler.yml is the only thing
        that encodes how often a staging-promoted commit ships. It fires every
        day, after the nightly staging promotion has had time to push its tag,
        while release-publish.yml has no schedule trigger. The promotion
        pipeline also dispatches the scheduler when it tags (its step 6b), which
        covers a promotion that runs past the tick without adding a schedule.
        """
        self.assertNotIn("schedule", self.triggers, "release-publish.yml must remain dispatch-only")
        scheduler_path = _REPO_ROOT / ".github" / "workflows" / "release-scheduler.yml"
        scheduler_doc = yaml.safe_load(scheduler_path.read_text())
        scheduler_triggers = scheduler_doc.get(True, scheduler_doc.get("on", {}))
        schedules = scheduler_triggers.get("schedule", [])
        self.assertTrue(schedules, "release-scheduler.yml must declare a schedule")
        for entry in schedules:
            minute, hour, dom, month, dow = entry["cron"].split()
            self.assertEqual(dow, "*", f"'{entry['cron']}' pins a weekday; the cadence is daily")
            self.assertEqual(dom, "*", f"'{entry['cron']}' pins a day of month; the cadence is daily")
            self.assertEqual(month, "*", f"'{entry['cron']}' pins a month; the cadence is daily")
            # The exact time is test_release_scheduler_wiring.py's _RELEASE_CRON.
            del minute, hour

    def test_the_emergency_bypass_names_the_gate_it_bypasses(self):
        """`skip_rc_validation` names the RC suite, which is no longer the gate."""
        inputs = self.triggers["workflow_dispatch"]["inputs"]
        self.assertIn("skip_staging_validation", inputs)
        self.assertNotIn("skip_rc_validation", inputs)
        for step in self.jobs[_PUBLISH_JOB]["steps"]:
            self.assertNotIn(
                "SKIP_RC_VALIDATION",
                step.get("env", {}),
                f"{step.get('name')} still sets SKIP_RC_VALIDATION",
            )

    def test_both_jobs_carry_the_fork_guard(self):
        """AGENTS.md requires it on every job of a self-triggering credentialed workflow."""
        for name in (_GATE_JOB, _PUBLISH_JOB):
            self.assertIn(_FORK_GUARD, self.jobs[name]["if"], f"{name} is missing the fork guard")

    def test_the_gate_job_exposes_the_outputs_the_publish_job_reads(self):
        outputs = self.jobs[_GATE_JOB]["outputs"]
        self.assertIn("should_release", outputs)
        self.assertIn("release_commit", outputs)

    def test_publishing_is_gated_on_the_verdict(self):
        publish = self.jobs[_PUBLISH_JOB]
        needs = publish["needs"]
        self.assertIn(_GATE_JOB, [needs] if isinstance(needs, str) else needs)
        condition = " ".join(publish["if"].split())
        self.assertIn(f"needs.{_GATE_JOB}.outputs.should_release == 'true'", condition)

    def test_an_unattended_run_targets_the_gate_passing_commit(self):
        """Without the fallback the gate picks a commit the publish job ignores.

        Order is asserted, not just presence. Swapping the operands still
        satisfies "both are mentioned", and the swap is a real regression: on an
        emergency dispatch that names `target_commit` explicitly, the gate's
        commit would win and the wrong commit would be released.
        """
        step = self._step(_PUBLISH_JOB, "Calculate Next Release Version")
        target = " ".join(step["env"]["TARGET_COMMIT"].split())
        dispatch_at = target.find("inputs.target_commit")
        gate_at = target.find(f"needs.{_GATE_JOB}.outputs.release_commit")
        self.assertNotEqual(dispatch_at, -1, f"dispatch input missing from {target!r}")
        self.assertNotEqual(gate_at, -1, f"gate fallback missing from {target!r}")
        self.assertLess(
            dispatch_at,
            gate_at,
            f"an explicit target_commit must win over the gate's: {target!r}",
        )

    def test_the_gate_job_runs_the_mode_script(self):
        step = self._step(_GATE_JOB, "Decide")
        self.assertIn("decide_release_gate.sh", step["run"])
        self.assertEqual(step["env"]["EVENT_NAME"], "${{ github.event_name }}")
        self.assertEqual(step["env"]["SCHEDULE_GATE"], "${{ inputs.schedule_gate }}")

    def test_the_gate_job_sees_the_dispatched_target_commit(self):
        """The script refuses `evaluate`/`dry-run` alongside one; it needs to be told.

        Bare `inputs.target_commit`, never ORed with the gate's own answer: this
        is read to reject a combination, and a fallback here would make the
        check fire on the schedule path where no commit was named at all.
        """
        step = self._step(_GATE_JOB, "Decide")
        self.assertEqual(step["env"]["TARGET_COMMIT"], "${{ inputs.target_commit }}")

    def test_the_gate_job_checks_out_the_whole_tag_graph(self):
        """The verdict is made out of tags; a shallow clone answers 'nothing to release'."""
        step = self._step(_GATE_JOB, "Checkout repository")
        self.assertEqual(step["with"]["fetch-depth"], 0)
        self.assertIs(step["with"]["persist-credentials"], False)

    def test_the_gate_job_holds_no_write_permissions(self):
        """It only reads tags; the publish job is where write access belongs."""
        self.assertNotIn("permissions", self.jobs[_GATE_JOB])
        self.assertEqual(self.workflow["permissions"], {"contents": "read"})

    def test_every_publishing_step_still_sits_behind_the_eligibility_skip(self):
        """The job-level verdict does not stand in for the per-step eligibility skip."""
        gated = [
            step
            for step in self.jobs[_PUBLISH_JOB]["steps"]
            if step.get("name") not in (
                "Generate Release Bot Token",
                "Checkout repository",
                "Calculate Next Release Version",
                *_ARTIFACT_REGISTRY_LOGIN_STEPS,
                "Verify Release Eligibility",
            )
        ]
        self.assertTrue(gated, "publish job has no steps after eligibility")
        for step in gated:
            self.assertIn(
                "steps.verify-eligibility.outputs.skip_release != 'true'",
                step.get("if", ""),
                f"step {step.get('name')!r} is not behind the eligibility skip",
            )

    def test_the_release_is_published_with_the_release_bot_token(self):
        """The release tag and assets must be pushed with the GitHub App release bot token."""
        steps = self.jobs[_PUBLISH_JOB]["steps"]
        token_step = next(
            step
            for step in steps
            if str(step.get("uses", "")).startswith("actions/create-github-app-token@")
        )
        self.assertIn("RELEASE_BOT_APP_ID", token_step["with"]["client-id"])
        self.assertIn("RELEASE_BOT_APP_PRIVATE_KEY", token_step["with"]["private-key"])
        self.assertEqual(token_step["with"].get("permission-contents"), "write")
        self.assertEqual(token_step["with"].get("permission-workflows"), "write")
        checkout = next(
            step
            for step in steps
            if str(step.get("uses", "")).startswith("actions/checkout@")
        )
        self.assertIn(token_step.get("id", "release-token"), checkout["with"]["token"])

    def test_the_helm_chart_is_published_with_github_token_packages_credential(self):
        """Helm chart push to GHCR requires package write permissions, held by GITHUB_TOKEN."""
        step = self._step(_PUBLISH_JOB, "Package, Publish and Sign Helm Chart")
        self.assertEqual(step["env"]["GH_TOKEN"], "${{ secrets.GITHUB_TOKEN }}")

    def test_buildx_and_the_ghcr_login_come_before_the_tag_step_that_stamps_digests(self):
        """The tag step reads image digests with docker buildx imagetools from the
        candidate registry (GHCR when CANDIDATE_REGISTRY_PREFIX is unset), so buildx
        and the GHCR login must already be set up (#9408)."""
        names = [step.get("name") for step in self.jobs[_PUBLISH_JOB]["steps"]]
        tag = names.index("Create Git Tag")
        self.assertEqual("true", self._step(_PUBLISH_JOB, "Create Git Tag")["env"]["RELEASE_STAMP_IMAGE_DIGESTS"])
        self.assertLess(names.index("Set up Docker Buildx"), tag)
        self.assertLess(names.index("Log in to GitHub Container Registry"), tag)

    def test_the_release_tag_and_github_release_use_release_bot_token(self):
        """Git tag and GitHub release creation require the release bot token to bypass rulesets."""
        tag_step = self._step(_PUBLISH_JOB, "Create Git Tag")
        self.assertIn("steps.release-token.outputs.token", tag_step["env"]["GH_TOKEN"])
        release_step = self._step(_PUBLISH_JOB, "Publish GitHub Release")
        self.assertIn("steps.release-token.outputs.token", release_step["env"]["GH_TOKEN"])

    def test_publish_release_dispatches_docs_deploy_after_github_release(self):
        """Newly published GA releases refresh GitHub Pages installer scripts on main."""
        publish = self.jobs[_PUBLISH_JOB]
        self.assertEqual(publish["permissions"].get("actions"), "write")
        names = [step.get("name") for step in publish["steps"]]
        self.assertIn("Publish GitHub Release", names)
        self.assertIn("Refresh GitHub Pages Release Scripts", names)
        self.assertLess(
            names.index("Publish GitHub Release"),
            names.index("Refresh GitHub Pages Release Scripts"),
        )
        refresh_step = self._step(_PUBLISH_JOB, "Refresh GitHub Pages Release Scripts")
        self.assertEqual(refresh_step["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertIn("gh workflow run docs-deploy.yml --ref main", refresh_step["run"])

    def _step(self, job, name):
        for step in self.jobs[job]["steps"]:
            if step.get("name") == name:
                return step
        self.fail(f"step {name!r} not found in job {job!r}")


    def test_a_release_line_dispatch_reaches_the_gate_and_the_two_resolving_steps(self):
        """`release_line` is read by the gate (to refuse the resolver modes) and by the
        two steps that pick the candidate and the base; nothing after the tag needs it."""
        self.assertIn("release_line", self.triggers["workflow_dispatch"]["inputs"])
        for job, step in ((_GATE_JOB, "Decide"), (_PUBLISH_JOB, "Calculate Next Release Version"), (_PUBLISH_JOB, "Verify Release Eligibility")):
            with self.subTest(step=step):
                self.assertEqual(self._step(job, step)["env"]["RELEASE_LINE"], "${{ inputs.release_line }}")
        self.assertNotIn("RELEASE_LINE", self._step(_PUBLISH_JOB, "Create Git Tag").get("env", {}))


class RegistryWiringTest(unittest.TestCase):
    """The publish job reads the commit's images from vars.CANDIDATE_REGISTRY_PREFIX
    and publishes to vars.ADDITIONAL_RELEASE_REGISTRY_PREFIX beside the registry prefix.

    Unset, every script falls back to the one registry and no sign-in step
    runs. For an Artifact Registry repository in either, the job signs in to
    Google once before the first read and logs docker in to each host.
    """

    def setUp(self):
        self.job = _load()["jobs"][_PUBLISH_JOB]
        self.steps = self.job["steps"]
        self.names = [step.get("name") for step in self.steps]

    def _step(self, name):
        return self.steps[self.names.index(name)]

    def test_every_step_reads_the_same_two_variables(self):
        """Job-level, so the eligibility check, the promotion, the signing and
        the chart cannot disagree; no step overrides either."""
        for variable in ("CANDIDATE_REGISTRY_PREFIX", "ADDITIONAL_RELEASE_REGISTRY_PREFIX"):
            self.assertEqual(self.job["env"][variable], f"${{{{ vars.{variable} }}}}")
            for step in self.steps:
                self.assertNotIn(variable, step.get("env", {}), step.get("name"))

    def test_the_sign_in_comes_before_the_first_read(self):
        first_read = self.names.index("Verify Release Eligibility")
        positions = [self.names.index(name) for name in _ARTIFACT_REGISTRY_LOGIN_STEPS]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(positions[-1], first_read)

    def test_the_hosts_come_from_the_script_before_any_credential_exists(self):
        """The script validates each host; the workflow tests no variable itself."""
        hosts = self._step(_ARTIFACT_REGISTRY_HOSTS_STEP)
        self.assertEqual(hosts["id"], "artifact-registry-hosts")
        self.assertEqual(hosts["run"], _HOSTS_SCRIPT)
        self.assertNotIn("if", hosts)
        self.assertLess(self.names.index(_ARTIFACT_REGISTRY_HOSTS_STEP), self.names.index(_ARTIFACT_REGISTRY_AUTH_STEP))
        for step in self.steps:
            self.assertNotIn("docker.pkg.dev", str(step.get("if", "")), step.get("name"))

    def test_each_step_runs_only_for_a_host_the_script_resolved(self):
        self.assertEqual(
            self._step(_ARTIFACT_REGISTRY_AUTH_STEP).get("if"), f"{_CANDIDATE_HOST} != '' || {_ADDITIONAL_HOST} != ''"
        )
        self.assertEqual(self._step(_CANDIDATE_LOGIN_STEP).get("if"), f"{_CANDIDATE_HOST} != ''")
        self.assertEqual(self._step(_ADDITIONAL_LOGIN_STEP).get("if"), f"{_ADDITIONAL_HOST} != ''")

    def test_docker_logs_in_to_the_resolved_host_with_the_minted_token(self):
        auth = self._step(_ARTIFACT_REGISTRY_AUTH_STEP)
        self.assertEqual(auth["id"], "artifact-registry-auth")
        self.assertEqual(auth["with"]["token_format"], "access_token")
        for name, host in ((_CANDIDATE_LOGIN_STEP, _CANDIDATE_HOST), (_ADDITIONAL_LOGIN_STEP, _ADDITIONAL_HOST)):
            login = self._step(name)
            self.assertEqual(login["with"]["registry"], f"${{{{ {host} }}}}")
            self.assertEqual(login["with"]["username"], "oauth2accesstoken")
            self.assertEqual(login["with"]["password"], _ACCESS_TOKEN)

    def test_helm_is_handed_the_token_for_the_additional_registry(self):
        """Helm keeps its own logins and does not read docker's."""
        chart = self._step("Package, Publish and Sign Helm Chart")
        self.assertEqual(chart["env"]["ADDITIONAL_RELEASE_REGISTRY_TOKEN"], _ACCESS_TOKEN)

    def test_the_job_may_mint_the_google_credential(self):
        self.assertEqual(self.job["permissions"]["id-token"], "write")



class ValidatedListSignInTest(unittest.TestCase):
    """The carry's sign-in: a failure means a release without a list, never a failed release."""

    AUTH = "Authenticate to Google Cloud for the Validated Capabilities list"
    LOGIN = "Make the Validated Capabilities credential the active account"
    PACKAGE = "Package Release Bundle, Generate SBOMs & OpenVEX"

    def setUp(self):
        self.steps = _load()["jobs"][_PUBLISH_JOB]["steps"]
        self.names = [step.get("name") for step in self.steps]

    def _step(self, name):
        return self.steps[self.names.index(name)]

    def test_both_steps_come_before_the_packaging_that_reads_the_bucket(self):
        package = self.names.index(self.PACKAGE)
        self.assertLess(self.names.index(self.AUTH), self.names.index(self.LOGIN))
        self.assertLess(self.names.index(self.LOGIN), package)

    def test_neither_step_can_fail_the_release(self):
        for name in (self.AUTH, self.LOGIN):
            self.assertIs(self._step(name).get("continue-on-error"), True, name)

    def test_the_login_runs_only_after_a_sign_in_that_succeeded(self):
        auth_id = self._step(self.AUTH)["id"]
        self.assertIn(f"steps.{auth_id}.outcome == 'success'", self._step(self.LOGIN)["if"])

    def test_the_login_refuses_an_empty_credential_path(self):
        # gcloud auth login with an empty --cred-file falls back to the interactive browser flow.
        self.assertIn("${GOOGLE_GHA_CREDS_PATH:?", self._step(self.LOGIN)["run"])


if __name__ == "__main__":
    unittest.main()

"""Unit tests for .github/scripts/cloud_build_submit.sh.

docker-publish-gcp.yml runs every Cloud Build through it. It submits again only
when the build died on BuildKit's "flightcontrol: exceeded retry timeout" (#3911),
up to three times with a growing pause, or on a registry "429 Too Many Requests"
(#7033, #7666), once; each on a budget of its own. Otherwise it exits with
gcloud's own status. A fake `gcloud` on PATH plays each
outcome from a script file, one line per call.
"""

import os
import pathlib
import re
import subprocess
import tempfile
import textwrap
import time
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / ".github" / "scripts" / "cloud_build_submit.sh"
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "docker-publish-gcp.yml"
_DEPLOY = _REPO_ROOT / "hack" / "ci-deploy.sh"

_FLIGHTCONTROL = "Step #1: #37 ERROR: flightcontrol: exceeded retry timeout"
_RATE_LIMIT = (
    'Step #5 - "kube-proxy": #4 ERROR: failed to copy: httpReadSeeker: failed open: '
    "unexpected status code https://mirror.gcr.io/v2/library/golang/manifests/sha256:ea30: "
    "429 Too Many Requests"
)
_OTHER_FAILURE = "Step #1: #12 ERROR: failed to solve: process did not complete successfully"
_SCHEDULER_OK_LINE = (
    "  ok   the scheduler's line for 'HTTP 429 Too Many Requests' still says 'failed: provider rate limit'"
)
_GCLOUD_FAIL_EXIT = 1
_USAGE_EXIT = 2
_RETRY_WARNING = "::warning title=Cloud Build retried (#3911)::"
_RATE_LIMIT_WARNING = "::warning title=Cloud Build retried (#7033)::"

# Each line of the plan is "<exit code> <message>"; call N plays line N.
_FAKE_GCLOUD = textwrap.dedent(
    """\
    #!/usr/bin/env bash
    set -euo pipefail
    echo "$*" >> "$FAKE_CALLS"
    n=$(wc -l < "$FAKE_CALLS" | tr -d ' ')
    line=$(sed -n "${n}p" "$FAKE_PLAN")
    code=${line%% *}
    msg=${line#* }
    printf '%b\n' "$msg"
    exit "$code"
    """
)


class CloudBuildSubmitTest(unittest.TestCase):
    def run_script(self, plan_lines, args=("builds-arg", "."), backoff_seconds=0, flightcontrol_backoff_seconds=0):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            bin_dir = tmp_path / "bin"
            bin_dir.mkdir()
            gcloud = bin_dir / "gcloud"
            gcloud.write_text(_FAKE_GCLOUD)
            gcloud.chmod(0o755)
            plan = tmp_path / "plan"
            plan.write_text("".join(f"{line}\n" for line in plan_lines))
            calls = tmp_path / "calls"
            calls.write_text("")
            env = dict(os.environ)
            env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
            env["FAKE_PLAN"] = str(plan)
            env["FAKE_CALLS"] = str(calls)
            env["CI_BUILD_RATE_LIMIT_BACKOFF_SECONDS"] = str(backoff_seconds)
            env["CI_BUILD_FLIGHTCONTROL_BACKOFF_SECONDS"] = str(flightcontrol_backoff_seconds)
            result = subprocess.run(
                ["bash", str(_SCRIPT), *args],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            return result, calls.read_text().splitlines()

    def test_a_green_build_is_submitted_once(self):
        result, calls = self.run_script(["0 build ok"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(calls, ["builds submit builds-arg ."])
        self.assertNotIn(_RETRY_WARNING, result.stdout)

    def test_a_flightcontrol_death_is_submitted_again_and_warned(self):
        result, calls = self.run_script([f"{_GCLOUD_FAIL_EXIT} {_FLIGHTCONTROL}", "0 build ok"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertIn(_RETRY_WARNING, result.stdout)
        # The first attempt's log still reaches the job.
        self.assertIn(_FLIGHTCONTROL, result.stdout)

    def test_a_rate_limit_death_is_submitted_again_and_warned(self):
        result, calls = self.run_script([f"{_GCLOUD_FAIL_EXIT} {_RATE_LIMIT}", "0 build ok"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertIn(_RATE_LIMIT_WARNING, result.stdout)
        self.assertIn("resubmit 1 of 1", result.stdout)
        self.assertIn("in 0s", result.stdout)
        # The first attempt's log still reaches the job.
        self.assertIn(_RATE_LIMIT, result.stdout)

    def test_the_rate_limit_resubmit_waits_out_the_backoff(self):
        start = time.monotonic()
        result, calls = self.run_script([f"{_GCLOUD_FAIL_EXIT} {_RATE_LIMIT}", "0 build ok"], backoff_seconds=2)
        self.assertEqual(result.returncode, 0)
        self.assertGreaterEqual(time.monotonic() - start, 2, "the resubmit waited the backoff")

    def test_a_log_with_both_lines_gets_the_rate_limit_backoff(self):
        # A rate-limited pull that BuildKit also reports as flightcontrol is
        # treated as the 429, so the resubmit waits out the limit (#7666).
        both = f"{_FLIGHTCONTROL}\\n{_RATE_LIMIT}"
        start = time.monotonic()
        result, calls = self.run_script([f"{_GCLOUD_FAIL_EXIT} {both}", "0 build ok"], backoff_seconds=2)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertGreaterEqual(time.monotonic() - start, 2, "the resubmit waited the backoff")
        self.assertIn(_RATE_LIMIT_WARNING, result.stdout)
        self.assertNotIn(_RETRY_WARNING, result.stdout)

    def test_a_second_rate_limit_death_fails_without_a_third_submit(self):
        result, calls = self.run_script(
            [f"{_GCLOUD_FAIL_EXIT} {_RATE_LIMIT}", f"{_GCLOUD_FAIL_EXIT} {_RATE_LIMIT}", "0 never reached"]
        )
        self.assertEqual(result.returncode, _GCLOUD_FAIL_EXIT)
        self.assertEqual(len(calls), 2)

    def test_flightcontrol_and_rate_limit_spend_separate_budgets(self):
        # One of each, in either order, is within both budgets.
        for first, second in ((_FLIGHTCONTROL, _RATE_LIMIT), (_RATE_LIMIT, _FLIGHTCONTROL)):
            with self.subTest(first=first[:20]):
                result, calls = self.run_script(
                    [f"{_GCLOUD_FAIL_EXIT} {first}", f"{_GCLOUD_FAIL_EXIT} {second}", "0 build ok"]
                )
                self.assertEqual(result.returncode, 0)
                self.assertEqual(len(calls), 3)
                self.assertIn(_RETRY_WARNING, result.stdout)
                self.assertIn(_RATE_LIMIT_WARNING, result.stdout)

    def test_a_rate_limit_after_flightcontrol_resubmits_still_gets_only_one(self):
        result, calls = self.run_script(
            [f"{_GCLOUD_FAIL_EXIT} {_FLIGHTCONTROL}", f"{_GCLOUD_FAIL_EXIT} {_RATE_LIMIT}",
             f"{_GCLOUD_FAIL_EXIT} {_RATE_LIMIT}", "0 never reached"]
        )
        self.assertEqual(result.returncode, _GCLOUD_FAIL_EXIT)
        self.assertEqual(len(calls), 3)

    def test_a_near_miss_of_the_rate_limit_line_is_not_retried(self):
        near_miss = _RATE_LIMIT.replace("429 Too Many Requests", "404 Not Found")
        result, calls = self.run_script([f"{_GCLOUD_FAIL_EXIT} {near_miss}", "0 never reached"])
        self.assertEqual(result.returncode, _GCLOUD_FAIL_EXIT)
        self.assertEqual(len(calls), 1)
        self.assertNotIn(_RATE_LIMIT_WARNING, result.stdout)

    def test_an_informational_ok_line_mentioning_429_is_not_retried(self):
        # verify_scheduler_failure_line.py prints this ok line during the build;
        # a subsequent failure must not be treated as a registry rate limit (#7666).
        result, calls = self.run_script(
            [f"{_GCLOUD_FAIL_EXIT} {_SCHEDULER_OK_LINE}\\n{_OTHER_FAILURE}", "0 never reached"]
        )
        self.assertEqual(result.returncode, _GCLOUD_FAIL_EXIT)
        self.assertEqual(len(calls), 1)
        self.assertNotIn(_RATE_LIMIT_WARNING, result.stdout)

    def test_an_informational_ok_line_does_not_prevent_resubmit_on_real_rate_limit(self):
        result, calls = self.run_script(
            [f"{_GCLOUD_FAIL_EXIT} {_SCHEDULER_OK_LINE}\\n{_RATE_LIMIT}", "0 build ok"]
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(calls), 2)
        self.assertIn(_RATE_LIMIT_WARNING, result.stdout)

    def test_three_flightcontrol_deaths_are_each_submitted_again(self):
        # One immediate resubmit was not enough: on 12-15 and 12-17 a publish
        # died on it twice in a row (#3911).
        result, calls = self.run_script([f"{_GCLOUD_FAIL_EXIT} {_FLIGHTCONTROL}"] * 3 + ["0 build ok"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(calls), 4)
        self.assertEqual(result.stdout.count(_RETRY_WARNING), 3)
        for n in (1, 2, 3):
            self.assertIn(f"resubmit {n} of 3", result.stdout)

    def test_a_fourth_flightcontrol_death_fails_without_a_fifth_submit(self):
        result, calls = self.run_script([f"{_GCLOUD_FAIL_EXIT} {_FLIGHTCONTROL}"] * 4 + ["0 never reached"])
        self.assertEqual(result.returncode, _GCLOUD_FAIL_EXIT)
        self.assertEqual(len(calls), 4)

    def test_each_flightcontrol_resubmit_waits_longer(self):
        # The Nth resubmit waits N times the backoff: 1s, then 2s.
        start = time.monotonic()
        result, calls = self.run_script(
            [f"{_GCLOUD_FAIL_EXIT} {_FLIGHTCONTROL}"] * 2 + ["0 build ok"], flightcontrol_backoff_seconds=1
        )
        self.assertEqual(result.returncode, 0)
        self.assertGreaterEqual(time.monotonic() - start, 3, "the two resubmits waited 1s and 2s")
        self.assertIn("again in 1s", result.stdout)
        self.assertIn("again in 2s", result.stdout)

    def test_a_rate_limit_does_not_spend_the_flightcontrol_budget(self):
        result, calls = self.run_script(
            [f"{_GCLOUD_FAIL_EXIT} {_RATE_LIMIT}"] + [f"{_GCLOUD_FAIL_EXIT} {_FLIGHTCONTROL}"] * 3 + ["0 build ok"]
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(calls), 5)

    def test_a_log_with_both_lines_falls_through_to_flightcontrol_once_the_429_budget_is_spent(self):
        # As hack/ci-deploy.sh's smoke retry: the first both-lines death spends
        # the 429's one resubmit, the next ones spend flightcontrol's.
        both = f"{_FLIGHTCONTROL}\\n{_RATE_LIMIT}"
        result, calls = self.run_script([f"{_GCLOUD_FAIL_EXIT} {both}"] * 3 + ["0 build ok"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(calls), 4)
        self.assertEqual(result.stdout.count(_RATE_LIMIT_WARNING), 1)
        self.assertEqual(result.stdout.count(_RETRY_WARNING), 2)

    def test_the_flightcontrol_pattern_matches_the_smokes(self):
        # hack/ci-deploy.sh says the publish uses "the same pattern".
        def expanded(text, name, error_name):
            error = re.search(rf'^readonly {error_name}="([^"]*)"', text, re.M).group(1)
            pattern = re.search(rf'^readonly {name}="([^"]*)"', text, re.M).group(1)
            return pattern.replace("${" + error_name + "}", error)
        ours = expanded(_SCRIPT.read_text(), "FLIGHTCONTROL_PATTERN", "FLIGHTCONTROL_ERROR")
        smoke = expanded(_DEPLOY.read_text(), "BUILD_FLIGHTCONTROL_PATTERN", "BUILD_FLIGHTCONTROL_ERROR")
        self.assertEqual(ours, smoke)

    def test_the_phrase_outside_an_error_line_is_not_retried(self):
        # A log that only quotes the phrase (a test step echoing it, say) earns nothing.
        quoted = "Step #1: #9 checking the retry for 'flightcontrol: exceeded retry timeout'"
        result, calls = self.run_script([f"{_GCLOUD_FAIL_EXIT} {quoted}\\n{_OTHER_FAILURE}", "0 never reached"])
        self.assertEqual(result.returncode, _GCLOUD_FAIL_EXIT)
        self.assertEqual(len(calls), 1)
        self.assertNotIn(_RETRY_WARNING, result.stdout)

    def test_the_bare_phrase_line_beside_the_error_line_still_matches(self):
        # A real publish log (12-17): the ERROR line, then the bare phrase.
        real = f"{_FLIGHTCONTROL}\\nStep #1: flightcontrol: exceeded retry timeout"
        result, calls = self.run_script([f"{_GCLOUD_FAIL_EXIT} {real}", "0 build ok"])
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(calls), 2)

    def test_any_other_failure_is_not_retried(self):
        result, calls = self.run_script([f"{_GCLOUD_FAIL_EXIT} {_OTHER_FAILURE}", "0 never reached"])
        self.assertEqual(result.returncode, _GCLOUD_FAIL_EXIT)
        self.assertEqual(len(calls), 1)
        self.assertNotIn(_RETRY_WARNING, result.stdout)

    def test_gclouds_own_exit_status_is_kept(self):
        odd_exit = 7
        result, calls = self.run_script([f"{odd_exit} {_OTHER_FAILURE}"])
        self.assertEqual(result.returncode, odd_exit)
        self.assertEqual(len(calls), 1)

    def test_no_arguments_is_a_usage_error(self):
        result, calls = self.run_script(["0 never reached"], args=())
        self.assertEqual(result.returncode, _USAGE_EXIT)
        self.assertEqual(calls, [])


class PublishWorkflowUsesTheWrapperTest(unittest.TestCase):
    def test_every_cloud_build_in_the_gcp_publish_goes_through_the_wrapper(self):
        text = _WORKFLOW.read_text()
        self.assertNotIn("gcloud builds submit", text.replace("`gcloud builds submit`", ""))
        self.assertGreater(text.count(".github/scripts/cloud_build_submit.sh"), 1)


if __name__ == "__main__":
    unittest.main()

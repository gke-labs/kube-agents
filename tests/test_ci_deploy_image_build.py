"""Tests for the bounded image-build wait in hack/ci-deploy.sh section 4 (#3129).

On 2026-10-14 four smoke runs sat six hours in `gcloud builds submit`: the
command streams the build log from storage and returns when the stream ends,
and on two build nodes the stream stalled mid-push after Cloud Build had
already finished. Section 4 now submits with --async, prints the build id and
its Console URL first, polls `gcloud builds describe` for a terminal status
under a hard cap, and prints `gcloud builds log` only on failure.

Each test lifts the real section 4 text with the file-head constants and runs
it against a `gcloud` stub on PATH that answers `describe` from a scripted
sequence. What is pinned: SUCCESS on a later poll continues without reading
the log; a build that never reaches a terminal state exits at the cap naming
the build id (the test that keeps the loop from being simplified back into a
stream); FAILURE prints the log and exits non-zero; a `describe` call that
errors is polled again rather than failing the run; the region the worker
pool needs reaches every call; a build that ended failed on BuildKit's
"flightcontrol: exceeded retry timeout" (#3911) is submitted up to three more times, each after a longer backoff; one
that ended failed on a registry "429 Too Many Requests" (#7033) is submitted up
to twice more, each after a backoff; the two budgets are counted apart; and no
other failure is resubmitted.
"""

import os
import pathlib
import re
import subprocess
import tempfile
import time
import unittest

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_DEPLOY = _REPO_ROOT / "hack" / "ci-deploy.sh"

_BUILD_START = "# ─── 4. Build Container Images"
_BUILD_END = "# ─── 5. Chart Deployment"

_BUILD_ID = "2110451680007950336"
_BUILD_URL = f"https://console.cloud.google.com/cloud-build/builds/{_BUILD_ID}?project=1"
_LOG_LINE = "Step #1: ERROR: failed to push"
# What the second and third submits return, so a test can tell the builds apart.
_RETRY_BUILD_ID = "2110451680007950337"
_THIRD_BUILD_ID = "2110451680007950338"
_FLIGHTCONTROL_LOG_LINE = "Step #1: #37 ERROR: flightcontrol: exceeded retry timeout"
_RETRY_WARNING = "#3911"
# mirror.gcr.io's rate limit, as Cloud Build logs it on a base-image pull (#7033).
_RATE_LIMIT_LOG_LINE = (
    'Step #5 - "kube-proxy": #4 ERROR: failed to copy: httpReadSeeker: failed open: '
    "unexpected status code https://mirror.gcr.io/v2/library/golang/manifests/sha256:ea30: "
    "429 Too Many Requests"
)
_RATE_LIMIT_WARNING = "#7033"
# The platform image's verify step prints this whenever it runs
# (deploy/docker/plugins/verify_scheduler_failure_line.py): the phrase, on a
# line that is not an error (#9211).
_SCHEDULER_OK_LINE = (
    "Step #2 - \"platform\":   ok   the scheduler's line for 'HTTP 429 Too Many Requests' "
    "still says 'failed: provider rate limit'"
)

# Answers `builds submit` with the id and URL the real --format prints, one
# tab between (the Nth submit gets _BUILD_ID + N - 1, so the second is
# _RETRY_BUILD_ID); `builds describe` with the next status in
# GCLOUD_DESCRIBE_SEQUENCE (the last one repeats; ERR exits 1 with no
# status); `builds log` with the next line of GCLOUD_LOG_LINE split on "|" (the
# last one repeats), or one recognisable line. Every call's argv is appended to
# GCLOUD_CALLS.
_GCLOUD_STUB = f"""#!/bin/bash
echo "$*" >> "${{GCLOUD_CALLS}}"
case "$1 $2" in
  "builds submit")
    id=$(( {_BUILD_ID} + $(grep -c '^builds submit' "${{GCLOUD_CALLS}}") - 1 ))
    printf '%s\\t{_BUILD_URL}\\n' "${{id}}"; exit 0 ;;
  "builds describe")
    n="$(grep -c '^builds describe' "${{GCLOUD_CALLS}}")"
    set -- ${{GCLOUD_DESCRIBE_SEQUENCE}}
    [ "${{n}}" -gt "$#" ] && n="$#"
    status="$(eval "echo \\${{${{n}}}}")"
    if [ "${{status}}" = "ERR" ]; then echo "ERROR: (gcloud.builds.describe) connection reset" >&2; exit 1; fi
    echo "${{status}}"; exit 0 ;;
  "builds log")
    n="$(grep -c '^builds log' "${{GCLOUD_CALLS}}")"
    IFS='|' read -r -a lines <<< "${{GCLOUD_LOG_LINE:-{_LOG_LINE}}}"
    [ "${{n}}" -gt "${{#lines[@]}}" ] && n="${{#lines[@]}}"
    printf '%b\\n' "${{lines[$((n - 1))]}}"; exit 0 ;;
esac
exit 0
"""


def _text():
    return _CI_DEPLOY.read_text(encoding="utf-8")


def _constants_block():
    return "\n".join(line for line in _text().splitlines() if line.startswith("readonly "))


def _build_section():
    text = _text()
    start = text.find(_BUILD_START)
    assert start != -1, f"{_BUILD_START!r} not found in hack/ci-deploy.sh"
    end = text.find(_BUILD_END, start)
    assert end != -1, f"{_BUILD_END!r} not found after {_BUILD_START!r}"
    return text[start:end]


class CiDeployImageBuildTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir()
        stub = self.bin_dir / "gcloud"
        stub.write_text(_GCLOUD_STUB)
        stub.chmod(0o755)
        self.calls = root / "gcloud-calls"
        self.calls.write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    # A test that reaches a terminal status never waits on the cap, so the
    # default only has to outlast a slow runner: at 2 s, a loaded runner hit it
    # after two ERR polls and failed "ERR ERR SUCCESS". The cap test passes 1.
    def _run(self, describe_sequence, cap_seconds=60, region_args="", max_errors=20, log_line=_LOG_LINE, backoff_seconds=0,
             flightcontrol_backoff_seconds=0):
        script = "\n".join(
            [
                "set -euo pipefail",
                "unset RC_COMMIT_SHA",
                'export AR_REPO="us-central1-docker.pkg.dev/p/r"',
                'export TAG="pr-1-abc"',
                'export PROJECT_ID="kube-agents-evals-36"',
                'export HERMES_AGENT_TAG="v0"',
                "BUILD_WORKER_ARGS=(--machine-type=e2-highcpu-8)",
                region_args,
                "A2A_OPERATOR_ENV_ARGS=()",
                # Section 2b-ii admits the bridge concurrency; section 4 hands it to the operator.
                'MODE_NEXT_BRIDGE_CONCURRENCY="4"',
                _constants_block(),
                _build_section(),
                'echo "REACHED SECTION 5"',
            ]
        )
        env = {
            **os.environ,
            "PATH": f"{self.bin_dir}:{os.environ['PATH']}",
            "GCLOUD_CALLS": str(self.calls),
            "GCLOUD_DESCRIBE_SEQUENCE": describe_sequence,
            "GCLOUD_LOG_LINE": log_line,
            # The real values are 4200 s, 15 s and 60 s; the tests shrink the
            # poll to zero, and the cap test shrinks the cap, so a
            # never-terminal build ends in seconds.
            "CI_BUILD_WAIT_CAP_SECONDS": str(cap_seconds),
            "CI_BUILD_POLL_INTERVAL_SECONDS": "0",
            "CI_BUILD_CALL_TIMEOUT_SECONDS": "5",
            "CI_BUILD_DESCRIBE_MAX_CONSECUTIVE_ERRORS": str(max_errors),
            # The real backoff is 300 s; the tests do not wait on it.
            "CI_BUILD_RATE_LIMIT_BACKOFF_SECONDS": str(backoff_seconds),
            # The real flightcontrol backoff is 60 s times the resubmit's number.
            "CI_BUILD_FLIGHTCONTROL_BACKOFF_SECONDS": str(flightcontrol_backoff_seconds),
        }
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, env=env, timeout=120,
        )

    def _calls(self, prefix):
        return [ln for ln in self.calls.read_text().splitlines() if ln.startswith(prefix)]

    def test_success_on_a_later_poll_continues_without_reading_the_log(self):
        result = self._run("QUEUED WORKING SUCCESS")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED SECTION 5", result.stdout)
        self.assertIn("✓ Container image builds finished", result.stdout)
        self.assertEqual(len(self._calls("builds describe")), 3, self.calls.read_text())
        self.assertEqual(self._calls("builds log"), [], "the log is read only on failure")
        submit = self._calls("builds submit")
        self.assertEqual(len(submit), 1, self.calls.read_text())
        self.assertIn(" --async", submit[0], "the submit must not wait on the log stream")
        # The id and URL go out before the first poll, so a run killed while
        # polling still names the build it was waiting for.
        self.assertIn(_BUILD_ID, result.stdout)
        self.assertIn(_BUILD_URL, result.stdout)
        self.assertLess(result.stdout.index(_BUILD_ID), result.stdout.index("✓ Container image builds finished"))

    def test_a_build_that_never_reaches_a_terminal_state_exits_at_the_cap_naming_the_build(self):
        result = self._run("WORKING", cap_seconds=1)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("REACHED SECTION 5", result.stdout)
        combined = result.stdout + result.stderr
        self.assertIn(_BUILD_ID, combined)
        self.assertRegex(combined, r"(?i)cap|did not reach a terminal|within 1s")
        self.assertGreaterEqual(len(self._calls("builds describe")), 1, self.calls.read_text())
        self.assertEqual(len(self._calls("builds log")), 1, "the log is printed on the way out")
        self.assertEqual(len(self._calls("builds cancel")), 1, "a build the loop gave up on is cancelled")

    def test_a_failed_build_prints_its_log_and_exits_nonzero(self):
        result = self._run("WORKING FAILURE")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        combined = result.stdout + result.stderr
        self.assertIn("FAILURE", combined)
        self.assertIn(_BUILD_ID, combined)
        self.assertIn(_LOG_LINE, result.stdout, "gcloud builds log output must reach the job log")
        self.assertNotIn("REACHED SECTION 5", result.stdout)
        self.assertEqual(self._calls("builds cancel"), [], "a build that ended needs no cancel")

    def test_a_describe_that_errors_is_polled_again(self):
        result = self._run("ERR ERR SUCCESS")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self._calls("builds describe")), 3, self.calls.read_text())
        self.assertIn("REACHED SECTION 5", result.stdout)

    def test_a_describe_that_keeps_erroring_fails_the_run_before_the_cap(self):
        # A bad region or a revoked permission errors every time; that ends the
        # run after the consecutive-error bound, not after 70 minutes.
        result = self._run("ERR", cap_seconds=600, max_errors=3)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self._calls("builds describe")), 3, self.calls.read_text())
        self.assertIn("3 times in a row", result.stdout + result.stderr)
        # The warning names the call's real exit status, not the counter's.
        self.assertIn("describe 2110451680007950336 exited 1 (", result.stdout)
        self.assertIn(_BUILD_ID, result.stdout + result.stderr)
        self.assertEqual(len(self._calls("builds log")), 1)
        self.assertEqual(len(self._calls("builds cancel")), 1)

    def test_describe_and_log_carry_the_worker_pools_region(self):
        # The submit's region rides in BUILD_WORKER_ARGS as before; the two
        # new calls take it from BUILD_REGION_ARGS, which section 2c derives
        # beside it.
        result = self._run("FAILURE", region_args="BUILD_REGION_ARGS=(--region=us-central1)")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        for prefix in ("builds describe", "builds log"):
            for call in self._calls(prefix):
                self.assertIn("--region=us-central1", call, call)
            self.assertGreaterEqual(len(self._calls(prefix)), 1, prefix)

    def test_a_flightcontrol_failure_is_submitted_once_more_and_can_succeed(self):
        result = self._run("WORKING FAILURE SUCCESS", log_line=_FLIGHTCONTROL_LOG_LINE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED SECTION 5", result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 2, self.calls.read_text())
        self.assertIn(_FLIGHTCONTROL_LOG_LINE, result.stdout, "the first build's log still reaches the job log")
        warning = [ln for ln in result.stderr.splitlines() if ln.startswith("WARNING:") and _RETRY_WARNING in ln]
        self.assertEqual(len(warning), 1, result.stderr)
        self.assertIn(_BUILD_ID, warning[0], "the warning names the build that failed")
        self.assertIn("resubmit 1 of 3", warning[0])
        self.assertIn("in 0s", warning[0], "the warning says how long it waits")
        # The second build is the one polled to SUCCESS.
        self.assertIn(_RETRY_BUILD_ID, result.stdout)
        self.assertIn(_RETRY_BUILD_ID, self._calls("builds describe")[-1])
        self.assertEqual(self._calls("builds cancel"), [], "a build that ended needs no cancel")

    def test_a_flightcontrol_failure_that_repeats_twice_still_builds_on_the_third_resubmit(self):
        # #3911, 12-14: four builds died on flightcontrol and so did each one's
        # single resubmit. Up to three resubmits now, each after a longer wait.
        result = self._run("FAILURE FAILURE FAILURE SUCCESS", log_line=_FLIGHTCONTROL_LOG_LINE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED SECTION 5", result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 4, self.calls.read_text())
        warnings = [ln for ln in result.stderr.splitlines() if ln.startswith("WARNING:") and _RETRY_WARNING in ln]
        self.assertEqual([("resubmit %d of 3" % n) in w for n, w in enumerate(warnings, 1)], [True] * 3, result.stderr)

    def test_each_flightcontrol_resubmit_waits_longer(self):
        start = time.monotonic()
        result = self._run("FAILURE FAILURE SUCCESS", log_line=_FLIGHTCONTROL_LOG_LINE, flightcontrol_backoff_seconds=1)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        # 1 s before the first resubmit, 2 s before the second.
        self.assertGreaterEqual(time.monotonic() - start, 3, "the resubmits waited 1 s, then 2 s")
        warnings = [ln for ln in result.stderr.splitlines() if ln.startswith("WARNING:") and _RETRY_WARNING in ln]
        self.assertIn("in 1s", warnings[0])
        self.assertIn("in 2s", warnings[1])

    def test_the_default_flightcontrol_backoff_is_a_minute_per_resubmit(self):
        self.assertIn(
            'readonly BUILD_FLIGHTCONTROL_BACKOFF_SECONDS="${CI_BUILD_FLIGHTCONTROL_BACKOFF_SECONDS:-60}"',
            _constants_block(),
        )

    def test_a_fourth_flightcontrol_failure_fails_the_run(self):
        result = self._run("FAILURE", log_line=_FLIGHTCONTROL_LOG_LINE)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("REACHED SECTION 5", result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 4, self.calls.read_text())
        self.assertEqual(len(self._calls("builds log")), 4, self.calls.read_text())
        self.assertIn(str(int(_BUILD_ID) + 3), result.stderr, "the error names the fourth build")
        self.assertIn("again, after its 3 resubmit(s) (#3911)", result.stderr)

    def test_a_wrapped_flightcontrol_error_is_submitted_again(self):
        # buildx wraps BuildKit's error: the phrase can sit after other text on
        # the ERROR: line, as the 429 can.
        wrapped = "Step #1: ERROR: failed to solve: DeadlineExceeded: flightcontrol: exceeded retry timeout"
        result = self._run("FAILURE SUCCESS", log_line=wrapped)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self._calls("builds submit")), 2, self.calls.read_text())
        self.assertIn(_RETRY_WARNING, result.stderr)

    def test_the_phrase_off_an_error_line_is_not_submitted_again(self):
        # Matched on BuildKit's error line only, as the 429 is (#9211).
        result = self._run("FAILURE", log_line=f"Step #2: ok   flightcontrol: exceeded retry timeout is retried\\n{_LOG_LINE}")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 1, self.calls.read_text())
        self.assertNotIn(_RETRY_WARNING, result.stderr)

    def test_the_resubmit_repeats_the_first_submit_exactly(self):
        self._run("FAILURE", log_line=_FLIGHTCONTROL_LOG_LINE)
        submits = self._calls("builds submit")
        self.assertEqual(len(submits), 4, self.calls.read_text())
        self.assertEqual(len(set(submits)), 1)

    def test_a_rate_limited_build_is_submitted_once_more_and_can_succeed(self):
        result = self._run("WORKING FAILURE SUCCESS", log_line=_RATE_LIMIT_LOG_LINE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED SECTION 5", result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 2, self.calls.read_text())
        warning = [ln for ln in result.stderr.splitlines() if ln.startswith("WARNING:") and _RATE_LIMIT_WARNING in ln]
        self.assertEqual(len(warning), 1, result.stderr)
        self.assertIn(_BUILD_ID, warning[0], "the warning names the build that failed")
        self.assertIn("resubmit 1 of 2", warning[0])
        self.assertIn("in 0s", warning[0], "the warning says how long it waits")
        self.assertIn(_RETRY_BUILD_ID, self._calls("builds describe")[-1])

    def test_the_rate_limit_resubmit_waits_out_the_backoff(self):
        start = time.monotonic()
        result = self._run("FAILURE SUCCESS", log_line=_RATE_LIMIT_LOG_LINE, backoff_seconds=2)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertGreaterEqual(time.monotonic() - start, 2, "the resubmit waited the backoff")

    def test_a_rate_limited_build_gets_a_second_resubmit_and_can_succeed(self):
        result = self._run("FAILURE FAILURE SUCCESS", log_line=_RATE_LIMIT_LOG_LINE)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("REACHED SECTION 5", result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 3, self.calls.read_text())
        warning = [ln for ln in result.stderr.splitlines() if ln.startswith("WARNING:") and _RATE_LIMIT_WARNING in ln]
        self.assertEqual(len(warning), 2, result.stderr)
        self.assertIn("resubmit 2 of 2", warning[1])
        self.assertIn(_THIRD_BUILD_ID, self._calls("builds describe")[-1])

    def test_an_ok_line_naming_429_does_not_make_a_failure_a_rate_limit(self):
        # #9211: the verify step's ok line is in the log whenever it runs; a compile
        # error after it is not resubmitted, and not blamed on the registry.
        result = self._run("FAILURE", log_line=f"{_SCHEDULER_OK_LINE}\\n{_LOG_LINE}")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 1, self.calls.read_text())
        self.assertNotIn(_RATE_LIMIT_WARNING, result.stderr)

    def test_an_ok_line_naming_429_does_not_stop_a_real_rate_limit_resubmit(self):
        result = self._run("FAILURE SUCCESS", log_line=f"{_SCHEDULER_OK_LINE}\\n{_RATE_LIMIT_LOG_LINE}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self._calls("builds submit")), 2, self.calls.read_text())
        self.assertIn(_RATE_LIMIT_WARNING, result.stderr)

    def test_the_rate_limit_pattern_is_the_publish_workflows(self):
        # #9211 took .github/scripts/cloud_build_submit.sh's match (#7666); the
        # presubmit smoke and main's publish must agree on which builds to retry.
        submit = (_REPO_ROOT / ".github" / "scripts" / "cloud_build_submit.sh").read_text()
        published = re.search(r"^readonly RATE_LIMIT_PATTERN='([^']*)'$", submit, re.M).group(1)
        deploy = _CI_DEPLOY.read_text()
        phrase = re.search(r'^readonly BUILD_RATE_LIMIT_ERROR="([^"]*)"$', deploy, re.M).group(1)
        pattern = re.search(r'^readonly BUILD_RATE_LIMIT_PATTERN="([^"]*)"$', deploy, re.M).group(1)
        self.assertEqual(pattern.replace("${BUILD_RATE_LIMIT_ERROR}", phrase), published)

    def test_a_third_rate_limited_build_fails_the_run(self):
        result = self._run("FAILURE", log_line=_RATE_LIMIT_LOG_LINE)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("REACHED SECTION 5", result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 3, self.calls.read_text())
        self.assertIn(_THIRD_BUILD_ID, result.stderr, "the error names the last build")
        self.assertIn("again, after its 2 resubmits (#7033)", result.stderr)

    def test_a_rate_limited_resubmit_that_meets_flightcontrol_gets_that_flakes_resubmit(self):
        # 12-03 #7974: a 429, then flightcontrol on the resubmit. The budgets are
        # counted apart, so the flake still gets its own resubmit.
        result = self._run(
            "FAILURE FAILURE SUCCESS",
            log_line=f"{_RATE_LIMIT_LOG_LINE}|{_FLIGHTCONTROL_LOG_LINE}|{_LOG_LINE}",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self._calls("builds submit")), 3, self.calls.read_text())
        self.assertIn(_RATE_LIMIT_WARNING, result.stderr)
        self.assertIn(_RETRY_WARNING, result.stderr)

    def test_a_flightcontrol_flake_does_not_spend_the_rate_limit_budget(self):
        result = self._run(
            "FAILURE FAILURE FAILURE SUCCESS",
            log_line=f"{_FLIGHTCONTROL_LOG_LINE}|{_RATE_LIMIT_LOG_LINE}|{_RATE_LIMIT_LOG_LINE}|{_LOG_LINE}",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self._calls("builds submit")), 4, self.calls.read_text())

    def test_a_log_with_both_lines_gets_the_rate_limit_backoff(self):
        # A rate-limited pull that BuildKit also reports as flightcontrol is
        # treated as the 429, so the resubmit waits out the limit.
        both = f"{_RATE_LIMIT_LOG_LINE} {_FLIGHTCONTROL_LOG_LINE}"
        start = time.monotonic()
        result = self._run("FAILURE SUCCESS", log_line=f"{both}|{_LOG_LINE}", backoff_seconds=2)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertGreaterEqual(time.monotonic() - start, 2, "the resubmit waited the backoff")
        warning = [ln for ln in result.stderr.splitlines() if ln.startswith("WARNING:")]
        self.assertEqual(len(warning), 1, result.stderr)
        self.assertIn(_RATE_LIMIT_WARNING, warning[0])

    def test_a_spent_rate_limit_budget_still_leaves_the_flightcontrol_resubmit(self):
        result = self._run(
            "FAILURE FAILURE FAILURE SUCCESS",
            log_line=f"{_RATE_LIMIT_LOG_LINE}|{_RATE_LIMIT_LOG_LINE}|{_FLIGHTCONTROL_LOG_LINE}|{_LOG_LINE}",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self._calls("builds submit")), 4, self.calls.read_text())
        warnings = [ln for ln in result.stderr.splitlines() if ln.startswith("WARNING:")]
        self.assertEqual(len(warnings), 3, result.stderr)
        self.assertIn("resubmit 1 of 2", warnings[0])
        self.assertIn("resubmit 2 of 2", warnings[1])
        self.assertIn("resubmit 1 of 3", warnings[2])
        self.assertIn(_RETRY_WARNING, warnings[2])

    def test_a_fourth_flightcontrol_after_a_rate_limit_fails_the_run(self):
        result = self._run(
            "FAILURE",
            log_line=f"{_RATE_LIMIT_LOG_LINE}|{_FLIGHTCONTROL_LOG_LINE}",
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        # One rate-limit resubmit, then three flightcontrol ones.
        self.assertEqual(len(self._calls("builds submit")), 5, self.calls.read_text())
        self.assertIn(str(int(_BUILD_ID) + 4), result.stderr)
        self.assertIn("after its 3 resubmit(s) (#3911)", result.stderr)

    def test_the_default_rate_limit_backoff_outlasts_the_limit_window(self):
        self.assertIn(
            'readonly BUILD_RATE_LIMIT_BACKOFF_SECONDS="${CI_BUILD_RATE_LIMIT_BACKOFF_SECONDS:-300}"',
            _constants_block(),
        )

    def test_a_rate_limited_build_that_ended_other_than_failure_is_not_submitted_again(self):
        for status in ("TIMEOUT", "CANCELLED", "INTERNAL_ERROR"):
            with self.subTest(status=status):
                self.calls.write_text("")
                result = self._run(status, log_line=_RATE_LIMIT_LOG_LINE)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(len(self._calls("builds submit")), 1, self.calls.read_text())

    def test_another_status_code_is_not_submitted_again(self):
        result = self._run("FAILURE", log_line=_RATE_LIMIT_LOG_LINE.replace("429 Too Many Requests", "404 Not Found"))
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 1, self.calls.read_text())
        self.assertNotIn(_RATE_LIMIT_WARNING, result.stderr)

    def test_a_near_miss_of_the_flightcontrol_line_is_not_submitted_again(self):
        result = self._run("FAILURE", log_line="Step #1: #37 ERROR: flightcontrol: retry timeout")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 1, self.calls.read_text())

    def test_a_build_that_ended_other_than_failure_is_not_submitted_again(self):
        # TIMEOUT, CANCELLED and the rest ended for another reason, even when
        # an earlier step logged the line and recovered.
        for status in ("TIMEOUT", "CANCELLED", "INTERNAL_ERROR"):
            with self.subTest(status=status):
                self.calls.write_text("")
                result = self._run(status, log_line=_FLIGHTCONTROL_LOG_LINE)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertEqual(len(self._calls("builds submit")), 1, self.calls.read_text())

    def test_describe_errors_are_not_submitted_again_even_with_flightcontrol_in_the_log(self):
        result = self._run("ERR", max_errors=2, log_line=_FLIGHTCONTROL_LOG_LINE)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 1, self.calls.read_text())
        self.assertEqual(len(self._calls("builds cancel")), 1, self.calls.read_text())

    def test_a_failure_without_flightcontrol_is_not_submitted_again(self):
        result = self._run("FAILURE")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 1, self.calls.read_text())
        self.assertNotIn(_RETRY_WARNING, result.stdout + result.stderr)

    def test_a_cap_timeout_is_not_submitted_again_even_with_flightcontrol_in_its_log(self):
        # Only a build that ended failed is a flightcontrol flake; one the loop
        # gave up on is cancelled and fails the run as before.
        result = self._run("WORKING", cap_seconds=1, log_line=_FLIGHTCONTROL_LOG_LINE)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self._calls("builds submit")), 1, self.calls.read_text())
        self.assertEqual(len(self._calls("builds cancel")), 1, self.calls.read_text())

    def test_the_region_args_are_derived_before_section_4(self):
        text = _text()
        self.assertIn("BUILD_REGION_ARGS=(", text)
        self.assertLess(text.index("BUILD_REGION_ARGS=("), text.index(_BUILD_START))


if __name__ == "__main__":
    unittest.main(verbosity=2)

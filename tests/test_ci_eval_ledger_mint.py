"""Tests for the ledger-token mint's retry in hack/ci-eval-pr.sh.

`run_one_unit` mints its own installation token after it has taken its locks
(task, stream, infra), and a unit that cannot mint releases them and returns
without a run. Before #2562 that cost the repetition its run directory, the
fan-out recorded it `MISSING`, and the gate graded `MISSING` at rung
CHECK_DID_NOT_RUN -- blocking, with a reason line that reads "a harness or
agent crash, not infrastructure". Two GitHub incidents on 2026-10-07 made
every attempt answer HTTP 500 and redded unrelated pull requests that way.
Now a mint that runs out on a transient failure leaves a record in place of
the run (`record_unit_not_run`) that the gate excludes as infrastructure;
`UnitNotRunTest` below runs the real `run_one_unit` to show it, and
bench/tests/test_unit_not_run.py grades the record through the real gate.

The retry still decides whether the repetition is lost at all, and none of
this is visible from a run where GitHub answers. What has to hold:

* a failure that another attempt could survive is retried, up to a bound;
* a credential fault -- the wrong PEM, the wrong installation -- is not, so it
  is reported on the first attempt rather than three sleeps later, by a caller
  that is holding two locks the whole time;
* an exhausted retry still never falls back to the mounted PAT, which is the
  behaviour #994 added the App for;
* an exhausted retry says it was transient (the retryable code, and the mint's
  last line in LEDGER_MINT_LAST_FAILURE), and a refusal says it was not, because
  only the first is recorded as infrastructure.

The functions are extracted from the script and executed with the network half
stubbed out, so these assertions are against the code that ships.
"""

import json
import pathlib
import re
import subprocess
import tempfile
import textwrap
import time
import unittest

from tests.testing.common import (
    RENEWAL_AFTER_STALL_SECONDS,
    RENEWAL_NAP_SETTLE_SECONDS,
    RENEWAL_NAP_STOP_BOUND_SECONDS,
    RENEWAL_NAP_TICK_SECONDS,
    RENEWAL_WRITE_STALL_SECONDS,
    STALLED_RENEWAL_WRITE,
    find_renewal_trap_offenders,
    get_isolated_test_env,
)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
_CI_EVAL_PR = _REPO_ROOT / "hack" / "ci-eval-pr.sh"
_LEDGER_MINT = _REPO_ROOT / "hack" / "ledger_token_mint.py"

# What the stub reports, mirroring _ledger_token_mint's own contract: the
# retryable code is read out of the script rather than written here, because a
# test that supplies both halves of an agreement cannot detect them diverging.
_TERMINAL_RC = 1

# The renewal tests below poll with these, through the wait_until helper
# in LedgerTokenRenewalTest._run; together they give about twenty seconds.
# Nominal completion is two to five seconds (a two-second period, then
# one-second retries), the bound sits inside the subprocess's sixty-second
# timeout, and the slack is for a saturated runner, where the unit-test job
# ran one file per CPU in three shards.
_RENEWAL_POLLS = 40
_RENEWAL_POLL_SECONDS = 0.5
_SUBPROCESS_TIMEOUT_SECONDS = 60


def _extract(pattern, what):
    text = _CI_EVAL_PR.read_text(encoding="utf-8")
    match = re.search(pattern, text, re.S | re.M)
    assert match, f"could not find {what} in hack/ci-eval-pr.sh"
    return match.group(0)


def _retryable_rc():
    line = _extract(r"^LEDGER_MINT_RETRYABLE=(\d+)$", "LEDGER_MINT_RETRYABLE")
    return int(line.split("=", 1)[1])


def _attempts():
    line = _extract(r"^LEDGER_MINT_ATTEMPTS=(\d+)$", "LEDGER_MINT_ATTEMPTS")
    return int(line.split("=", 1)[1])


class LedgerMintRetryTest(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)

    def _run(self, outcomes):
        """Run mint_ledger_token against a stub that returns `outcomes` in turn.

        Each entry is an exit code, or None to mint successfully. Returns
        (returncode, calls, stderr, token) -- `calls` being how many times the
        stub was reached, which is the property the bound is about.
        """
        script = "\n".join(
            [
                "set -euo pipefail",
                _extract(r"^LEDGER_MINT_RETRYABLE=\d+$", "LEDGER_MINT_RETRYABLE"),
                _extract(r"^LEDGER_MINT_ATTEMPTS=\d+$", "LEDGER_MINT_ATTEMPTS"),
                _extract(r"^LEDGER_GRADING_MINT_BODY=[^\n]*$", "LEDGER_GRADING_MINT_BODY"),
                _extract(r"^mint_ledger_token\(\) \{.*?^\}", "mint_ledger_token"),
                # The real function runs in a command substitution, so a shell
                # variable it sets would not survive back into the caller. The
                # count goes in a file for the same reason.
                'echo 0 > "${COUNT_FILE}"',
                "_ledger_token_mint() {",
                # The grading mint must pin its reads: a bodiless mint inherits
                # the installation's whole grant, issues: write included since
                # the ledger reset's grant (2026-09-22).
                '  [ "${LEDGER_MINT_BODY:-}" = "${LEDGER_GRADING_MINT_BODY}" ] || { echo "grading mint did not send its read body" >&2; return 98; }',
                '  local n=$(( $(cat "${COUNT_FILE}") + 1 ))',
                '  echo "${n}" > "${COUNT_FILE}"',
                '  local outcome; outcome="$(sed -n "${n}p" "${OUTCOME_FILE}")"',
                '  if [ "${outcome}" = "ok" ]; then',
                '    echo "tok-stub 2026-09-01T12:00:00Z"',
                "    return 0",
                "  fi",
                '  echo "stub diagnostic before the last line" >&2',
                '  echo "stub failure ${n}" >&2',
                '  return "${outcome}"',
                "}",
                # Retrying for real would put the suite's own wall clock inside
                # the backoff ladder. The delays are asserted separately, off
                # the source, so nothing here depends on them being short.
                "sleep() { :; }",
                'mint_ledger_token "unit-under-test" || echo "MINT_RC=$?"',
                'echo "TOKEN=${BENCH_GITHUB_TOKEN:-}"',
                'echo "LAST_FAILURE=${LEDGER_MINT_LAST_FAILURE:-}"',
            ]
        )
        count_file = self.tmp / "count"
        outcome_file = self.tmp / "outcomes"
        key_file = self.tmp / "ledger.pem"
        key_file.write_text("not a real key -- the mint itself is stubbed\n")
        outcome_file.write_text(
            "".join(("ok" if o is None else str(o)) + "\n" for o in outcomes)
        )
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            env=get_isolated_test_env(
                overrides={
                    "COUNT_FILE": str(count_file),
                    "OUTCOME_FILE": str(outcome_file),
                    "EVAL_LEDGER_APP_KEY_FILE": str(key_file),
                    "EVAL_LEDGER_APP_ID": "4739812",
                    "EVAL_LEDGER_INSTALLATION_ID": "157029058",
                    "BENCH_GITHUB_TOKEN": "the-mounted-pat",
                    "EVAL_GRADING_LOG": str(self.tmp / "eval-grading.log"),
                }
            ),
        )
        rc_line = [ln for ln in proc.stdout.splitlines() if ln.startswith("MINT_RC=")]
        token_line = [ln for ln in proc.stdout.splitlines() if ln.startswith("TOKEN=")][-1]
        last_line = [ln for ln in proc.stdout.splitlines() if ln.startswith("LAST_FAILURE=")][-1]
        self.last_failure = last_line.split("=", 1)[1]
        return (
            int(rc_line[-1].split("=", 1)[1]) if rc_line else 0,
            int(count_file.read_text().strip()),
            proc.stderr,
            token_line.split("=", 1)[1],
        )

    def test_a_transient_failure_is_retried_and_the_mint_recovers(self):
        retryable = _retryable_rc()
        rc, calls, _, token = self._run([retryable, retryable, None])
        self.assertEqual(0, rc)
        self.assertEqual(3, calls)
        self.assertEqual("tok-stub", token)

    def test_a_credential_fault_is_reported_on_the_first_attempt(self):
        # Not a bound worth spending: a PEM that is not this App's is not going
        # to become one, and the caller is holding the task lock and the infra
        # lock while it waits to find that out.
        rc, calls, err, token = self._run([_TERMINAL_RC, None, None])
        self.assertEqual(1, rc)
        self.assertEqual(1, calls)
        self.assertIn("could not mint a ledger read token", err)
        self.assertEqual("the-mounted-pat", token)
        # Still the mint's own words for the log, which now pass through a file.
        self.assertIn("stub failure 1", err)
        self.assertEqual("stub failure 1", self.last_failure)

    def test_the_retries_are_bounded(self):
        retryable = _retryable_rc()
        attempts = _attempts()
        # The ceiling is asserted against a literal as well as against the
        # behaviour: reading the bound out of the script and then checking the
        # script honours it would pass at any bound, including one that keeps a
        # unit sitting on the task lock and the infra lock for an hour.
        self.assertLessEqual(attempts, 5, "a retrying unit holds both locks the whole time")
        rc, calls, _, _ = self._run([retryable] * (attempts + 3))
        self.assertEqual(retryable, rc)
        self.assertEqual(attempts, calls)

    def test_an_exhausted_retry_says_it_was_transient_and_keeps_the_last_line(self):
        # What run_one_unit records the repetition as infrastructure on: the
        # retryable code, and the last attempt's diagnostic for the reason.
        retryable = _retryable_rc()
        attempts = _attempts()
        rc, _, _, _ = self._run([retryable] * attempts)
        self.assertEqual(retryable, rc)
        self.assertEqual(f"stub failure {attempts}", self.last_failure)

    def test_a_refusal_after_a_transient_failure_is_not_transient(self):
        # The last answer decides: a 401 on the second attempt is a credential
        # fault, whatever the first attempt hit.
        rc, calls, _, _ = self._run([_retryable_rc(), _TERMINAL_RC, None])
        self.assertEqual(1, rc)
        self.assertEqual(2, calls)

    def test_an_exhausted_retry_does_not_fall_back_to_the_mounted_pat(self):
        # The whole point of #994: a smoke test that passes on the PAT proves
        # nothing about the App credential it was changed to exercise.
        retryable = _retryable_rc()
        rc, _, err, token = self._run([retryable] * _attempts())
        self.assertEqual(retryable, rc)
        self.assertEqual("the-mounted-pat", token)
        self.assertIn("not falling back to the mounted PAT", err)

    def test_no_key_file_means_no_mint_and_no_retry(self):
        # Unset EVAL_LEDGER_APP_KEY_FILE is how a local run keeps using the PAT.
        script = "\n".join(
            [
                "set -euo pipefail",
                _extract(r"^LEDGER_MINT_RETRYABLE=\d+$", "LEDGER_MINT_RETRYABLE"),
                _extract(r"^LEDGER_MINT_ATTEMPTS=\d+$", "LEDGER_MINT_ATTEMPTS"),
                _extract(r"^mint_ledger_token\(\) \{.*?^\}", "mint_ledger_token"),
                '_ledger_token_mint() { echo "the mint must not run" >&2; return 1; }',
                'EVAL_LEDGER_APP_KEY_FILE=""',
                'mint_ledger_token "unit-under-test"',
                'echo "TOKEN=${BENCH_GITHUB_TOKEN:-}"',
            ]
        )
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            env=get_isolated_test_env(overrides={"BENCH_GITHUB_TOKEN": "the-mounted-pat"}),
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertNotIn("the mint must not run", proc.stderr)
        self.assertIn("TOKEN=the-mounted-pat", proc.stdout)


_SCORING = _REPO_ROOT / "bench" / "kube_agents_bench" / "scoring.py"


class LedgerTokenRenewalTest(unittest.TestCase):
    """The unit's grading token is renewed into a file while devops-bench runs.

    oobe-first-run-audits' first repetition spent 1h18m in its stack on
    2026-10-17 and 2026-10-18, so the token minted just before launch had
    expired when the inject lane's github_writes safeguard read GitHub: a 401,
    a rung-2 "checks errored" red on a run that wrote nothing. The checks read
    BENCH_GITHUB_TOKEN_FILE at verify time (bench/kube_agents_bench/forges.py),
    and these run the real start/stop pair with the mint stubbed and the
    renewal period cut to seconds.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)

    def _run(self, body, **env):
        key_file = self.tmp / "ledger.pem"
        key_file.write_text("not a real key -- the mint itself is stubbed\n")
        # stderr goes to a file rather than a pipe so the body can read what
        # the renewer has printed so far (RENEWER_LOG) while it is still
        # running; it is read back into proc.stderr once bash exits, so the
        # assertions see the same text they would from a pipe.
        log_file = self.tmp / "renewer.log"
        script = "\n".join(
            [
                "set -euo pipefail",
                f"RENEWAL_POLLS={_RENEWAL_POLLS}",
                f"RENEWAL_POLL_SECONDS={_RENEWAL_POLL_SECONDS}",
                # The one poll loop every body uses: runs the command until it
                # succeeds or the shared bound runs out, and falls through on
                # the bound so the test's assertions, not the loop, report it.
                "wait_until() {",
                '  for _ in $(seq 1 "${RENEWAL_POLLS}"); do',
                '    "$@" && return 0',
                '    command sleep "${RENEWAL_POLL_SECONDS}"',
                "  done",
                "  return 0",
                "}",
                # The renewer calls plain `sleep` once per tick and inherits
                # this function, which writes a `tick` line to its stderr
                # ahead of each sleep. The renewer's stderr is RENEWER_LOG, so
                # the ticks land in order with its own lines, and the ticks
                # before its "renewed after" line are a count the renewer
                # alone decides: the retry step is visible there whatever the
                # scheduler does to the stop. The bodies' own waits use
                # `command sleep` and are not counted; the stub's refusal is
                # terminal, so mint_ledger_token's own retry sleep never runs
                # here (and the renewer discards the mint's stderr anyway).
                "sleep() {",
                "  echo tick >&2",
                '  command sleep "$@"',
                "}",
                _extract(r"^LEDGER_MINT_RETRYABLE=\d+$", "LEDGER_MINT_RETRYABLE"),
                _extract(r"^LEDGER_MINT_ATTEMPTS=\d+$", "LEDGER_MINT_ATTEMPTS"),
                _extract(r"^LEDGER_GRADING_MINT_BODY=[^\n]*$", "LEDGER_GRADING_MINT_BODY"),
                _extract(r"^mint_ledger_token\(\) \{.*?^\}", "mint_ledger_token"),
                _extract(r"^start_ledger_token_renewal\(\) \{.*?^\}", "start_ledger_token_renewal"),
                _extract(r"^stop_ledger_token_renewal\(\) \{.*?^\}", "stop_ledger_token_renewal"),
                # Seconds rather than forty minutes, so the renewal is observable.
                "LEDGER_TOKEN_RENEW_SECONDS=2",
                "LEDGER_TOKEN_RENEW_TICK_SECONDS=1",
                "LEDGER_TOKEN_RENEW_RETRY_SECONDS=1",
                # Fails (a credential fault, so mint_ledger_token does not retry
                # it itself) as many times as MINT_FAILURES says, then mints.
                'echo 0 > "${COUNT_FILE}"',
                "_ledger_token_mint() {",
                '  local n=$(( $(cat "${COUNT_FILE}") + 1 ))',
                '  echo "${n}" > "${COUNT_FILE}"',
                '  if [ "${n}" -le "${MINT_FAILURES:-0}" ]; then echo "stub refusal ${n}" >&2; return 1; fi',
                '  echo "tok-renewed 2026-10-17T09:00:00Z"',
                "}",
                body,
            ]
        )
        overrides = {
            "EVAL_LEDGER_APP_KEY_FILE": str(key_file),
            "EVAL_LEDGER_APP_ID": "4739812",
            "EVAL_LEDGER_INSTALLATION_ID": "157029058",
            "BENCH_GITHUB_TOKEN": "tok-at-launch",
            "TOKEN_FILE": str(self.tmp / "unit.ledger-token"),
            "COUNT_FILE": str(self.tmp / "mint-count"),
            "EVAL_GRADING_LOG": str(self.tmp / "eval-grading.log"),
            "RENEWER_LOG": str(log_file),
        }
        overrides.update(env)
        with log_file.open("w", encoding="utf-8") as log:
            proc = subprocess.run(
                ["bash", "-c", script],
                stdout=subprocess.PIPE,
                stderr=log,
                text=True,
                timeout=_SUBPROCESS_TIMEOUT_SECONDS,
                env=get_isolated_test_env(overrides=overrides),
            )
        proc.stderr = log_file.read_text(encoding="utf-8")
        return proc

    def test_the_file_starts_with_the_launch_token_and_is_renewed_then_removed(self):
        proc = self._run(
            textwrap.dedent(
                """\
                start_ledger_token_renewal "case rep 1" "${TOKEN_FILE}"
                echo "EXPORTED=${BENCH_GITHUB_TOKEN_FILE}"
                echo "AT_LAUNCH=$(cat "${TOKEN_FILE}")"
                echo "MODE=$(stat -c %a "${TOKEN_FILE}" 2>/dev/null || stat -f %Lp "${TOKEN_FILE}")"
                wait_until grep -q tok-renewed "${TOKEN_FILE}"
                echo "RENEWED=$(cat "${TOKEN_FILE}")"
                renewer="${LEDGER_TOKEN_RENEWER}"
                stop_ledger_token_renewal "${TOKEN_FILE}"
                kill -0 "${renewer}" 2>/dev/null && echo "RENEWER=alive" || echo "RENEWER=gone"
                [ -e "${TOKEN_FILE}" ] && echo "FILE=left" || echo "FILE=removed"
                echo "UNSET=${BENCH_GITHUB_TOKEN_FILE:-}"
                """
            )
        )
        out = proc.stdout
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn(f"EXPORTED={self.tmp / 'unit.ledger-token'}", out)
        self.assertIn("AT_LAUNCH=tok-at-launch", out)
        self.assertIn("MODE=600", out)
        self.assertIn("RENEWED=tok-renewed", out)
        self.assertIn("RENEWER=gone", out)
        self.assertIn("FILE=removed", out)
        self.assertIn("UNSET=\n", out + "\n")
        self.assertNotIn("tok-renewed", proc.stderr, "a renewal never prints the token")

    def test_a_stop_during_a_nap_returns_at_once_and_leaves_no_nap(self):
        # With the real sleep and a long tick: a stop that waited the nap out,
        # or a nap left running with the run's output open, takes the tick.
        began = time.monotonic()
        proc = self._run(
            """\
            unset -f sleep
            LEDGER_TOKEN_RENEW_TICK_SECONDS="${NAP_TICK_SECONDS}"
            start_ledger_token_renewal "case rep 1" "${TOKEN_FILE}"
            sleep "${NAP_SETTLE_SECONDS}"
            stop_ledger_token_renewal "${TOKEN_FILE}"
            [ -e "${TOKEN_FILE}" ] && echo "FILE=left" || echo "FILE=removed"
            """,
            NAP_TICK_SECONDS=str(RENEWAL_NAP_TICK_SECONDS),
            NAP_SETTLE_SECONDS=str(RENEWAL_NAP_SETTLE_SECONDS),
        )
        elapsed = time.monotonic() - began
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("FILE=removed", proc.stdout)
        self.assertLess(elapsed, RENEWAL_NAP_STOP_BOUND_SECONDS)

    def test_a_stop_during_a_renewal_write_leaves_no_token_behind(self):
        # The stop used to kill the renewer outright: its write went on without
        # it and left a live token in the .next file after the stop's rm.
        proc = self._run(
            STALLED_RENEWAL_WRITE
            + textwrap.dedent(
                """\
                start_ledger_token_renewal "case rep 1" "${TOKEN_FILE}"
                : > "${STALL}"
                wait_until test -e "${STALLED}"
                [ -e "${STALLED}" ] && echo "WRITE=stalled" || echo "WRITE=never"
                stop_ledger_token_renewal "${TOKEN_FILE}"
                command sleep "${AFTER_STALL_SECONDS}"
                [ -e "${TOKEN_FILE}" ] && echo "FILE=left" || echo "FILE=removed"
                [ -e "${TOKEN_FILE}.next" ] && echo "NEXT=left" || echo "NEXT=removed"
                """
            ),
            STALL=str(self.tmp / "stall"),
            STALLED=str(self.tmp / "stalled"),
            WRITE_STALL_SECONDS=str(RENEWAL_WRITE_STALL_SECONDS),
            AFTER_STALL_SECONDS=str(RENEWAL_AFTER_STALL_SECONDS),
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("WRITE=stalled", proc.stdout)
        self.assertIn("FILE=removed", proc.stdout)
        self.assertIn("NEXT=removed", proc.stdout)

    def test_a_stop_during_a_renewal_mint_leaves_no_scratch_token_behind(self):
        # A SIGTERM that arrives while _ledger_token_mint is running triggers the
        # renewer's TERM trap as soon as _ledger_token_mint returns, before
        # mint_ledger_token reaches its own rm -rf "${scratch}".
        proc = self._run(
            textwrap.dedent(
                """\
                _ledger_token_mint() {
                  local n=$(( $(cat "${COUNT_FILE}") + 1 ))
                  echo "${n}" > "${COUNT_FILE}"
                  if [ -e "${STALL}" ]; then
                    : > "${STALLED}"
                    command sleep "${WRITE_STALL_SECONDS}"
                  fi
                  echo "tok-renewed 2026-10-17T09:00:00Z"
                }
                start_ledger_token_renewal "case rep 1" "${TOKEN_FILE}"
                : > "${STALL}"
                wait_until test -e "${STALLED}"
                [ -e "${STALLED}" ] && echo "MINT=stalled" || echo "MINT=never"
                stop_ledger_token_renewal "${TOKEN_FILE}"
                command sleep "${AFTER_STALL_SECONDS}"
                [ -e "${TOKEN_FILE}" ] && echo "FILE=left" || echo "FILE=removed"
                [ -e "${TOKEN_FILE}.next" ] && echo "NEXT=left" || echo "NEXT=removed"
                [ -e "${TOKEN_FILE}.mint" ] && echo "SCRATCH=left" || echo "SCRATCH=removed"
                """
            ),
            STALL=str(self.tmp / "stall"),
            STALLED=str(self.tmp / "stalled"),
            WRITE_STALL_SECONDS=str(RENEWAL_WRITE_STALL_SECONDS),
            AFTER_STALL_SECONDS=str(RENEWAL_AFTER_STALL_SECONDS),
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("MINT=stalled", proc.stdout)
        self.assertIn("FILE=removed", proc.stdout)
        self.assertIn("NEXT=removed", proc.stdout)
        self.assertIn("SCRATCH=removed", proc.stdout)

    def test_a_failed_renewal_is_retried_soon_rather_than_a_period_later(self):
        # Two refusals, then a mint. The renewer sleeps one tick per second:
        # at the retry step the mint that succeeds is on the fourth tick (two
        # for the period, one per retry); with the retry at a whole period it
        # would be on the sixth. The ticks the renewer writes before its
        # "renewed after" line are what tell the two apart, and that count
        # is the renewer's own: the fifth tick follows the line at once and
        # the sixth a second later, so a count taken at stop time would
        # depend on how fast the stop lands, but one taken from the log
        # ahead of the line does not. The wait bound is slack, not the
        # discriminator.
        #
        # The wait is on the renewer's "renewed after" line, not on the token
        # file: the renewer moves the new token into the file and only then
        # prints the line, so a stop issued as soon as the file changes can
        # kill it between the two and the assertion on the line fails. Once
        # the line is on record the file already holds the renewed token.
        proc = self._run(
            textwrap.dedent(
                """\
                start_ledger_token_renewal "case rep 1" "${TOKEN_FILE}"
                wait_until grep -q "renewed after" "${RENEWER_LOG}"
                echo "RENEWED=$(cat "${TOKEN_FILE}")"
                stop_ledger_token_renewal "${TOKEN_FILE}"
                """
            ),
            MINT_FAILURES="2",
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("RENEWED=tok-renewed", proc.stdout)
        self.assertIn("renewed after 2 failed attempt(s)", proc.stderr)
        before_the_line = proc.stderr.split("renewed after", 1)[0]
        ticks = len(re.findall(r"^tick$", before_the_line, re.M))
        self.assertEqual(4, ticks, proc.stderr)

    def test_a_failure_streak_warns_once_without_the_mints_error_block(self):
        # The mint's ERROR block says grading cannot proceed, which is false
        # while the file still holds a live token; repeated on every retry it
        # filled the job log for the rest of the unit.
        #
        # Waits on the renewer's "renewed after" line rather than the token
        # file, for the reason given in the test above: the line is printed
        # after the token swap, and a stop between the two loses it.
        proc = self._run(
            textwrap.dedent(
                """\
                start_ledger_token_renewal "case rep 1" "${TOKEN_FILE}"
                wait_until grep -q "renewed after" "${RENEWER_LOG}"
                echo "RENEWED=$(cat "${TOKEN_FILE}")"
                stop_ledger_token_renewal "${TOKEN_FILE}"
                echo "MINTS=$(cat "${COUNT_FILE}")"
                """
            ),
            MINT_FAILURES="3",
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("RENEWED=tok-renewed", proc.stdout)
        self.assertIn("MINTS=4", proc.stdout)
        self.assertEqual(1, proc.stderr.count("WARNING: case rep 1: could not renew"), proc.stderr)
        self.assertIn("(stub refusal 1); the previous token stays in", proc.stderr)
        self.assertNotIn("Grading a ledger issue needs it", proc.stderr)
        self.assertNotIn("ERROR:", proc.stderr)
        self.assertIn("renewed after 3 failed attempt(s)", proc.stderr)

    def test_the_renewer_ends_when_its_unit_is_gone(self):
        # A unit killed before it reaches stop_ledger_token_renewal must not
        # leave the loop running for the rest of the job.
        proc = self._run(
            textwrap.dedent(
                """\
                [ -n "${BASHPID:-}" ] || { echo "SKIP=no BASHPID"; exit 0; }
                ( start_ledger_token_renewal "case rep 1" "${TOKEN_FILE}"
                  echo "${LEDGER_TOKEN_RENEWER}" > "${TOKEN_FILE}.pid" )
                renewer="$(cat "${TOKEN_FILE}.pid")"
                renewer_gone=0
                gone() {
                  if ! kill -0 "$1" 2>/dev/null \
                    || grep -qs '^State:[[:space:]]*[ZX]' "/proc/$1/status" \
                    || ! kill -0 "$1" 2>/dev/null; then
                    renewer_gone=1
                    return 0
                  fi
                  return 1
                }
                wait_until gone "${renewer}"
                if [ "${renewer_gone}" -eq 1 ]; then
                  echo "RENEWER=gone"
                else
                  echo "RENEWER=alive"
                  kill "${renewer}" 2>/dev/null || true
                fi
                """
            )
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        if "SKIP=" in proc.stdout:
            self.skipTest("this bash has no BASHPID; the Prow image's does")
        self.assertIn("RENEWER=gone", proc.stdout)

    def test_nothing_is_renewed_without_the_app_key(self):
        # The mounted PAT does not expire, and there is nothing to mint it from.
        proc = self._run(
            textwrap.dedent(
                """\
                start_ledger_token_renewal "case rep 1" "${TOKEN_FILE}"
                echo "EXPORTED=${BENCH_GITHUB_TOKEN_FILE:-}"
                [ -e "${TOKEN_FILE}" ] && echo "FILE=written" || echo "FILE=none"
                stop_ledger_token_renewal "${TOKEN_FILE}"
                """
            ),
            EVAL_LEDGER_APP_KEY_FILE="",
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("EXPORTED=\n", proc.stdout)
        self.assertIn("FILE=none", proc.stdout)

    def test_run_one_unit_holds_the_renewal_around_devops_bench(self):
        unit = _lift_function("run_one_unit")
        start = unit.index('start_ledger_token_renewal "${name} rep ${rep}" "${token_file}"')
        bench = unit.index("uv run devops-bench")
        stop = unit.index('stop_ledger_token_renewal "${token_file}"')
        self.assertLess(unit.index('mint_ledger_token "${name} rep ${rep}"'), start)
        self.assertLess(start, bench)
        self.assertLess(bench, stop)

    def test_no_command_substitution_or_loop_jump_while_the_trap_is_armed(self):
        # bash 5.2 can drop a trapped signal during a loop jump (`continue` /
        # `break`) or re-enter the parser when a signal lands inside `$(...)`,
        # leaving `stop_ledger_token_renewal`'s `wait` blocked forever.
        start_fn = _lift_function("start_ledger_token_renewal")
        subshell = re.search(r"^\s*\(\n\s*waited=0.*?^\s*\) &$", start_fn, re.S | re.M)
        self.assertIsNotNone(subshell, "could not find the renewer subshell in start_ledger_token_renewal")
        offenders = find_renewal_trap_offenders(
            (
                ("start_ledger_token_renewal subshell", subshell.group(0)),
                ("mint_ledger_token", _lift_function("mint_ledger_token")),
                ("_ledger_token_mint", _lift_function("_ledger_token_mint")),
            )
        )
        self.assertEqual(offenders, [], "unsafe construct under an armed trap:\n" + "\n".join(offenders))

    def test_stop_returns_promptly_when_sleep_is_a_noop(self):
        proc = self._run(
            textwrap.dedent(
                """\
                [ -n "${BASHPID:-}" ] || { echo "SKIP=no BASHPID"; exit 0; }
                sleep() { :; }
                for _ in $(seq 1 20); do
                  start_ledger_token_renewal "case rep 1" "${TOKEN_FILE}"
                  stop_ledger_token_renewal "${TOKEN_FILE}"
                done
                echo "STOPPED=ok"
                """
            )
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        if "SKIP=" in proc.stdout:
            self.skipTest("this bash has no BASHPID; the Prow image's does")
        self.assertIn("STOPPED=ok", proc.stdout)


def _lift_function(name):
    return _extract(rf"^{name}\(\) \{{.*?^\}}", name)


def _lift_line(pattern, what):
    text = _CI_EVAL_PR.read_text(encoding="utf-8")
    match = re.search(pattern, text, re.M)
    assert match, f"could not find {what} in hack/ci-eval-pr.sh"
    return match.group(0)


# hack/ci_reset_agent_pulls.py as run_one_unit's reset meets it: the exit
# codes and the lines the real helper prints, by RESET_HELPER.
RESET_HELPER_STUB = """\
import os, sys
mode = os.environ.get("RESET_HELPER", "clean")
if mode == "github-500":
    print("  GET /repos/x/pulls answered HTTP 500; trying again in 2s", file=sys.stderr)
    print("ERROR: GitHub answered HTTP 500 Internal Server Error reading gke-agentic/kube-agents-evals-2-infra", file=sys.stderr)
    sys.exit(1)
if mode == "unclean":
    print("closed 0 pull request(s) and deleted 0 branch(es); 0 agent pull request(s) and 1 branch(es) remain")
    sys.exit(1)
print("closed 0 pull request(s) and deleted 0 branch(es); 0 agent pull request(s) and 0 branch(es) remain")
"""


class UnitNotRunTest(unittest.TestCase):
    """The real run_one_unit, with everything around the mint stubbed.

    A unit whose mint runs out on a transient failure writes a record in place
    of the run and counts as a finished repetition; one GitHub refused writes
    nothing and grades MISSING as before; and one whose mint succeeds but whose
    devops-bench writes nothing still grades MISSING -- the crash rung 2 is for.
    The same for the repository reset's mint on a case that requests a pull
    request. What the gate makes of the record is bench/tests/test_unit_not_run.py's.
    """

    maxDiff = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.state = self.tmp / "state"
        self.state.mkdir()
        self.finished = self.tmp / "finished"
        self.finished.write_text("")
        self.key = self.tmp / "ledger.pem"
        self.key.write_text("not a real key -- the mint itself is stubbed\n")

    def _unit(self, rep, grading_mint, reset_mint=None, phase="0", name="case-under-test", reset_helper="clean", drifted=None):
        """Run run_one_unit for one repetition.

        grading_mint / reset_mint: "ok", "transient" or "refused" -- what the
        stubbed mint answers on every attempt for that body.
        reset_helper: what the stubbed hack/ci_reset_agent_pulls.py does once
        the reset's mint is good -- "clean", "github-500" (its retries ran out
        on GitHub's answer; it exits 1, as the real helper does) or "unclean"
        (it ran and the read-back found a leftover).
        drifted: ``{case: reason}`` written into the fixture-drift directory,
        as kube_agents_bench.fixture_drift writes it before the fan-out.
        """
        drift_dir = self.tmp / "fixture-drift"
        drift_dir.mkdir(exist_ok=True)
        for case, reason in (drifted or {}).items():
            (drift_dir / case).write_text(reason + "\n", encoding="utf-8")
        hack = self.tmp / "hack"
        hack.mkdir(exist_ok=True)
        (hack / "ci_reset_agent_pulls.py").write_text(RESET_HELPER_STUB)
        script = "\n".join(
            [
                "set -euo pipefail",
                _lift_line(r"^readonly EVAL_INFRA_FAILURE_MARKER=.*$", "EVAL_INFRA_FAILURE_MARKER"),
                _lift_line(r"^readonly EVAL_NOT_RUN_DIR=.*$", "EVAL_NOT_RUN_DIR"),
                _lift_line(r"^readonly EVAL_NOT_RUN_STATUS=.*$", "EVAL_NOT_RUN_STATUS"),
                _lift_line(r"^readonly EVAL_INFLIGHT_GRACE_SECONDS=.*$", "EVAL_INFLIGHT_GRACE_SECONDS"),
                _lift_line(r"^readonly EVAL_INJECT_LOCAL_PORT_BASE=.*$", "EVAL_INJECT_LOCAL_PORT_BASE"),
                _lift_line(r"^readonly EVAL_TIMING_FILE=.*$", "EVAL_TIMING_FILE"),
                _lift_line(r"^readonly EVAL_SHAPE_FILE=.*$", "EVAL_SHAPE_FILE"),
                _lift_line(r"^readonly EVAL_RUN_TAG_FILE=.*$", "EVAL_RUN_TAG_FILE"),
                _lift_line(r"^readonly EVAL_WORKER_MEMORY_FILE=.*$", "EVAL_WORKER_MEMORY_FILE"),
                _lift_line(r"^readonly EVAL_PRIOR_PRS_FILE=.*$", "EVAL_PRIOR_PRS_FILE"),
                _lift_line(r"^readonly EVAL_SCRATCH_READS_FILE=.*$", "EVAL_SCRATCH_READS_FILE"),
                _lift_line(r"^readonly EVAL_GATEWAY_GONE_RC=.*$", "EVAL_GATEWAY_GONE_RC"),
                _lift_line(r"^readonly EVAL_INSTALL_GONE_MARKER=.*$", "EVAL_INSTALL_GONE_MARKER"),
                # run_one_unit writes the rep log here; a private one per run.
                'EVAL_LOG_DIR="$(mktemp -d)"',
                _extract(r"^LEDGER_MINT_RETRYABLE=\d+$", "LEDGER_MINT_RETRYABLE"),
                _extract(r"^LEDGER_MINT_ATTEMPTS=\d+$", "LEDGER_MINT_ATTEMPTS"),
                _extract(r"^LEDGER_RESET_MINT_ATTEMPTS=\d+$", "LEDGER_RESET_MINT_ATTEMPTS"),
                _extract(r"^LEDGER_RESET_MINT_RETRY_DELAY=\d+$", "LEDGER_RESET_MINT_RETRY_DELAY"),
                _extract(r"^LEDGER_TOKEN_RENEW_SECONDS=\d+$", "LEDGER_TOKEN_RENEW_SECONDS"),
                _extract(r"^LEDGER_TOKEN_RENEW_TICK_SECONDS=\d+$", "LEDGER_TOKEN_RENEW_TICK_SECONDS"),
                _extract(r"^LEDGER_TOKEN_RENEW_RETRY_SECONDS=\d+$", "LEDGER_TOKEN_RENEW_RETRY_SECONDS"),
                _extract(r"^LEDGER_GRADING_MINT_BODY=[^\n]*$", "LEDGER_GRADING_MINT_BODY"),
                _extract(r"^AGENT_PULLS_RESET_PERMISSIONS=[^\n]*$", "AGENT_PULLS_RESET_PERMISSIONS"),
                *(
                    _lift_function(f)
                    for f in (
                        "mint_ledger_token",
                        "start_ledger_token_renewal",
                        "stop_ledger_token_renewal",
                        "ledger_reset_token",
                        "forge_write_token",
                        "reset_agent_pulls",
                        "record_unit_not_run",
                        "finished_rep_count",
                        "case_repetitions",
                        "release_streams",
                        "skip_unit",
                        "run_one_unit",
                    )
                ),
                # The mint answers by body: the grading mint's reads, or the
                # reset's narrowed write. Every attempt the same answer.
                "_ledger_token_mint() {",
                '  local want="${RESET_MINT}"',
                '  [ "${LEDGER_MINT_BODY}" = "${LEDGER_GRADING_MINT_BODY}" ] && want="${GRADING_MINT}"',
                '  case "${want}" in',
                '    ok) echo "tok-stub 2026-10-07T18:00:00Z" ;;',
                '    transient) echo "GitHub answered HTTP 500 (Internal Server Error) minting for App 4739812 installation 157029058" >&2; return "${LEDGER_MINT_RETRYABLE}" ;;',
                '    *) echo "GitHub answered HTTP 401 (Unauthorized) minting for App 4739812 installation 157029058" >&2; return 1 ;;',
                "  esac",
                "}",
                "sleep() { command sleep 0.05; }",
                "lock_acquire() { return 0; }",
                "lock_release() { :; }",
                "ledger_audit_id_for_task() { :; }",
                "stream_case_count() { echo 1; }",
                "stream_stack_wait() { echo 0; }",
                "stream_lock_deadline() { echo 1; }",
                "unit_state_lock() { :; }",
                "release_state_lock() { :; }",
                "infra_lock_exempt() { return 1; }",
                "wait_platform_runs() { :; }",
                "unit_delegation_timeout() { echo 1; }",
                'unit_phase() { echo "${UNIT_PHASE}"; }',
                "unit_task_path() { echo \"$1\"; }",
                "_now_ms() { echo 1700000000000; }",
                "_ts_lines() { cat; }",
                # devops-bench, when it is reached at all, writes nothing:
                # the crash shape.
                'uv() { echo "devops-bench reached" >> "${FINISHED_FILE}"; echo "Traceback: crashed"; }',
                'finish_case() { echo "graded $2" >> "${FINISHED_FILE}"; }',
                'run_one_unit "${TASK_FILE}" "${CASE_NAME}" "${REP}" "" "" 1',
            ]
        )
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            env=get_isolated_test_env(
                overrides={
                    "STATE_DIR": str(self.state),
                    "ARTIFACT_DIR": str(self.tmp / "artifacts"),
                    "BENCH_DIR": str(self.tmp),
                    "FINISHED_FILE": str(self.finished),
                    "TASK_FILE": str(self.tmp / "task.yaml"),
                    "CASE_NAME": name,
                    "REP": str(rep),
                    "EVAL_REPETITIONS": "3",
                    "INFRA_LOCK_DEADLINE": "1",
                    "EVAL_CLUSTER_NAME": "c",
                    "EVAL_DEFAULT_LOCATION": "l",
                    "EVAL_LEDGER_APP_KEY_FILE": str(self.key),
                    "EVAL_LEDGER_APP_ID": "4739812",
                    "EVAL_GRADING_LOG": str(self.tmp / "eval-grading.log"),
                    "EVAL_LEDGER_INSTALLATION_ID": "157029058",
                    "EVAL_LEDGER_REPO": "gke-agentic/kube-agents-evals-2-infra",
                    "PROJECT_ID": "kube-agents-evals-2",
                    "GRADING_MINT": grading_mint,
                    "RESET_MINT": reset_mint or "ok",
                    "UNIT_PHASE": phase,
                    "SCRIPT_DIR": str(self.tmp / "hack"),
                    "RESET_HELPER": reset_helper,
                    "TMPDIR": str(self.tmp),
                    "FIXTURE_DRIFT_DIR": str(drift_dir),
                },
            ),
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        return proc

    def _dir(self, rep, name="case-under-test"):
        path = self.state / f"{name}.rep{rep}.dir"
        return path.read_text(encoding="utf-8").strip() if path.exists() else None

    def _record(self, rep):
        run_dir = self._dir(rep)
        self.assertTrue(run_dir, "the repetition named no run directory")
        return json.loads((pathlib.Path(run_dir) / "results.json").read_text(encoding="utf-8"))[0]

    def test_a_transient_mint_failure_is_recorded_as_infrastructure(self):
        proc = self._unit(2, "transient")
        record = self._record(2)
        self.assertEqual(1, len(record["errors"]))
        error = record["errors"][0]
        self.assertTrue(error.startswith("KUBE_AGENTS_INFRA_FAILURE: "), error)
        self.assertIn("ledger read token could not be minted before launch", error)
        self.assertIn("GitHub answered HTTP 500", error)
        self.assertEqual([], record["trajectory"])
        self.assertNotIn("devops-bench reached", self.finished.read_text())
        # Rep 2 of 3 with no sibling finished: not the case's last, so ungraded.
        self.assertNotIn("graded case-under-test", self.finished.read_text())
        self.assertIn("could not mint a ledger token", proc.stderr)

    def test_the_last_repetition_not_run_grades_its_case(self):
        # Reps 1 and 2 ran (state files written, as run_one_unit writes them);
        # rep 3's mint fails, and its record is the count's third.
        for rep in (1, 2):
            for suffix in ("start", "end", "dir"):
                (self.state / f"case-under-test.rep{rep}.{suffix}").write_text("1\n")
        self._unit(3, "transient")
        self.assertIn("graded case-under-test", self.finished.read_text())

    def test_a_repetition_not_run_before_the_last_leaves_the_case_ungraded(self):
        # Rep 2 of 3 lost to the mint: its record counts, but rep 3 has not
        # finished, so the case is not graded yet. finish_case is the last
        # repetition's to call, whichever way that one ends.
        (self.state / "case-under-test.rep1.start").write_text("1\n")
        (self.state / "case-under-test.rep1.end").write_text("1\n")
        (self.state / "case-under-test.rep1.dir").write_text("1\n")
        self._unit(2, "transient")
        self.assertTrue(self._record(2)["errors"][0].startswith("KUBE_AGENTS_INFRA_FAILURE: "))
        self.assertNotIn("graded", self.finished.read_text())

    def test_a_case_on_a_drifted_fixture_is_recorded_as_infrastructure_without_running(self):
        reason = "fixture-drift:version-laggard: cluster currentMasterVersion minor_behind_channel_default: observed the default"
        proc = self._unit(1, "ok", drifted={"case-under-test": reason})
        record = self._record(1)
        self.assertEqual([f"KUBE_AGENTS_INFRA_FAILURE: {reason}"], record["errors"])
        self.assertNotIn("devops-bench reached", self.finished.read_text())
        self.assertIn("a fixture it needs drifted", proc.stderr)
        self.assertNotIn("graded case-under-test", self.finished.read_text(), "rep 1 of 3 does not grade the case")

    def test_the_last_drifted_repetition_grades_its_case(self):
        reason = "fixture-drift:crashloop-workload: no OOMKilled termination"
        for rep in (1, 2, 3):
            self._unit(rep, "ok", drifted={"case-under-test": reason})
        self.assertIn("graded case-under-test", self.finished.read_text())
        self.assertNotIn("devops-bench reached", self.finished.read_text())

    def test_a_case_needing_no_drifted_fixture_runs_as_usual(self):
        self._unit(1, "ok", drifted={"some-other-case": "fixture-drift:version-laggard: observed the default"})
        self.assertIn("devops-bench reached", self.finished.read_text())
        self.assertFalse((self.state / "not-run").exists())

    def test_a_refused_mint_stays_missing(self):
        # A credential fault is not weather: no record, no state, MISSING.
        self._unit(2, "refused")
        self.assertIsNone(self._dir(2))
        self.assertFalse((self.state / "not-run").exists())
        self.assertEqual("", self.finished.read_text())

    def test_a_crash_after_a_good_mint_stays_missing(self):
        # The rung-2 shape this must not swallow: devops-bench ran and wrote
        # no results.json, so the repetition's run directory is empty.
        self._unit(2, "ok")
        self.assertIn("devops-bench reached", self.finished.read_text())
        self.assertEqual("", self._dir(2))
        self.assertFalse((self.state / "not-run").exists())

    def test_a_transient_reset_mint_failure_is_recorded_as_infrastructure(self):
        self._unit(1, "ok", reset_mint="transient", phase="1")
        error = self._record(1)["errors"][0]
        self.assertTrue(error.startswith("KUBE_AGENTS_INFRA_FAILURE: "), error)
        self.assertIn("repository reset's token could not be minted before launch", error)
        self.assertIn("GitHub answered HTTP 500", error)
        self.assertNotIn("devops-bench reached", self.finished.read_text())
        self.assertNotIn("graded case-under-test", self.finished.read_text())

    def test_a_refused_reset_mint_stays_missing(self):
        self._unit(1, "ok", reset_mint="refused", phase="1")
        self.assertIsNone(self._dir(1))
        self.assertNotIn("devops-bench reached", self.finished.read_text())

    def test_a_clean_reset_launches_the_unit(self):
        # The stub's happy path, so the two below are about the verdict.
        self._unit(1, "ok", phase="1")
        self.assertIn("devops-bench reached", self.finished.read_text())

    def test_a_reset_that_ran_out_on_github_stays_missing(self):
        # The mint was good and the reset's own reads ran out on GitHub's
        # 500s. Out of #2562's scope, which is the mint: this grades MISSING
        # as on main until the follow-up (#RESETFU) gives it a transient exit.
        self._unit(1, "ok", phase="1", reset_helper="github-500")
        self.assertIsNone(self._dir(1))
        self.assertFalse((self.state / "not-run").exists())
        self.assertNotIn("devops-bench reached", self.finished.read_text())

    def test_a_reset_that_left_the_repository_unclean_stays_missing(self):
        self._unit(1, "ok", phase="1", reset_helper="unclean")
        self.assertIsNone(self._dir(1))
        self.assertFalse((self.state / "not-run").exists())
        self.assertNotIn("devops-bench reached", self.finished.read_text())


class InfraMarkerContractTest(unittest.TestCase):
    def test_the_shell_marker_is_the_scorers(self):
        """The record is only infrastructure if the gate reads this exact word."""
        line = _lift_line(r"^readonly EVAL_INFRA_FAILURE_MARKER=.*$", "EVAL_INFRA_FAILURE_MARKER")
        scorer = re.search(r'^INFRA_FAILURE_MARKER = "([^"]+)"$', _SCORING.read_text(encoding="utf-8"), re.M)
        self.assertIsNotNone(scorer)
        self.assertEqual(scorer.group(1), line.split("=", 1)[1].strip('"'))

    def test_the_ladder_was_not_lengthened(self):
        # The fix for an incident is the record, not a longer wait: a unit
        # holds its task and stream locks while it retries.
        self.assertLessEqual(_attempts(), 3)


# Installed through PYTHONPATH: python imports sitecustomize at startup, so the
# mint module's urllib.request.urlopen is replaced before the mint runs. The
# request it was handed is written out for the test to read.
_FAKE_URLOPEN = textwrap.dedent(
    '''
    import io
    import json
    import os
    import urllib.error
    import urllib.request


    def _fake_urlopen(request, timeout=None):
        if request.full_url.endswith("/rate_limit"):
            # The budget read that follows a mint. Recorded apart from the
            # mint so the mint's own request stays what the tests assert.
            if os.environ.get("MINT_BUDGET_HTTP"):
                raise urllib.error.HTTPError(
                    request.full_url, int(os.environ["MINT_BUDGET_HTTP"]), "fake budget failure", {}, None
                )
            with open(os.environ["MINT_BUDGET_CAPTURE_FILE"], "w", encoding="utf-8") as fh:
                json.dump({"auth": request.get_header("Authorization")}, fh)
            return io.BytesIO(
                json.dumps({"resources": {"core": {"limit": 5000, "remaining": 4321, "reset": 1795100000}}}).encode()
            )
        record = {
            "url": request.full_url,
            "method": request.get_method(),
            "data": request.data.decode() if request.data is not None else None,
            "content_type": request.get_header("Content-type"),
            "auth_scheme": (request.get_header("Authorization") or "").split(" ", 1)[0],
        }
        with open(os.environ["MINT_CAPTURE_FILE"], "w", encoding="utf-8") as fh:
            json.dump(record, fh)
        # A BytesIO is already the context manager `with urlopen(...)` wants.
        return io.BytesIO(
            json.dumps({"token": "ghs_minted", "expires_at": "2026-09-23T16:00:00Z"}).encode()
        )


    urllib.request.urlopen = _fake_urlopen
    '''
)


class LedgerMintRequestTest(unittest.TestCase):
    """hack/ledger_token_mint.py, run for real through _ledger_token_mint against a faked GitHub.

    The retry tests above stub the mint in shell, so the lines that turn
    LEDGER_MINT_BODY into the POST's data and Content-Type never ran under
    test, and a regression there -- `data=mint_data` dropped, the `if
    mint_body:` inverted -- would mint the installation's whole grant (issues:
    write on every pool repository since the ledger reset's grant) and stay
    green. Here the real mint module signs with a throwaway RSA key and posts to
    a urlopen installed through sitecustomize, and the request is asserted.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.key = self.tmp / "throwaway.pem"
        try:
            gen = subprocess.run(
                ["openssl", "genrsa", "-out", str(self.key), "2048"],
                capture_output=True,
                text=True,
                timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            )
        except FileNotFoundError:  # pragma: no cover - a machine without openssl
            self.skipTest("openssl is not on PATH, and the mint signs its JWT with it")
        if gen.returncode != 0:  # pragma: no cover - an openssl that cannot generate a key
            self.skipTest(f"openssl could not generate a throwaway key: {gen.stderr}")
        (self.tmp / "sitecustomize.py").write_text(_FAKE_URLOPEN, encoding="utf-8")
        self.capture = self.tmp / "request.json"
        self.budget_capture = self.tmp / "budget-request.json"
        self.grading_log = self.tmp / "eval-grading.log"

    def _mint(self, call, expect_rc=0, ids=None, env=None):
        """ids: the EVAL_LEDGER_APP_ID / EVAL_LEDGER_INSTALLATION_ID pair to export,
        None for the ledger-reader App's, or {} to export neither. env: more
        for the child (MINT_BUDGET_HTTP makes the fake refuse the budget read)."""
        script = "\n".join(
            [
                "set -euo pipefail",
                # The mint module lives beside the script; the extracted
                # constant finds it through the same SCRIPT_DIR the script sets.
                f'SCRIPT_DIR="{_CI_EVAL_PR.parent}"',
                _extract(r"^LEDGER_MINT_SCRIPT=[^\n]*$", "LEDGER_MINT_SCRIPT"),
                _extract(r"^LEDGER_MINT_RETRYABLE=\d+$", "LEDGER_MINT_RETRYABLE"),
                _extract(r"^LEDGER_MINT_ATTEMPTS=\d+$", "LEDGER_MINT_ATTEMPTS"),
                _extract(r"^LEDGER_RESET_MINT_ATTEMPTS=\d+$", "LEDGER_RESET_MINT_ATTEMPTS"),
                _extract(r"^LEDGER_RESET_MINT_RETRY_DELAY=\d+$", "LEDGER_RESET_MINT_RETRY_DELAY"),
                _extract(r"^LEDGER_GRADING_MINT_BODY=[^\n]*$", "LEDGER_GRADING_MINT_BODY"),
                _extract(r"^LEDGER_BUDGET_PREFIX=[^\n]*$", "LEDGER_BUDGET_PREFIX"),
                _extract(r"^_ledger_token_mint\(\) \{.*?^\}", "_ledger_token_mint"),
                _extract(r"^mint_ledger_token\(\) \{.*?^\}", "mint_ledger_token"),
                _extract(r"^ledger_reset_token\(\) \{.*?^\}", "ledger_reset_token"),
                "sleep() { :; }",
                call,
            ]
        )
        exported = (
            {"EVAL_LEDGER_APP_ID": "4739812", "EVAL_LEDGER_INSTALLATION_ID": "157029058"}
            if ids is None
            else ids
        )
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            env=get_isolated_test_env(
                overrides={
                    "PYTHONPATH": str(self.tmp),
                    "MINT_CAPTURE_FILE": str(self.capture),
                    "MINT_BUDGET_CAPTURE_FILE": str(self.budget_capture),
                    "EVAL_LEDGER_APP_KEY_FILE": str(self.key),
                    "BENCH_GITHUB_TOKEN": "the-mounted-pat",
                    "EVAL_GRADING_LOG": str(self.grading_log),
                    **exported,
                    **(env or {}),
                },
                # A shell that has run the harness exports both ids; an id the
                # caller did not name must be absent, not inherited, or the
                # default case asserts the shell's value.
                absent=[key for key in ("EVAL_LEDGER_APP_ID", "EVAL_LEDGER_INSTALLATION_ID") if key not in exported],
            ),
        )
        self.assertEqual(expect_rc, proc.returncode, proc.stderr)
        if expect_rc != 0:
            return None, proc
        self.assertTrue(self.capture.exists(), "the faked urlopen was never reached: " + proc.stderr)
        return json.loads(self.capture.read_text(encoding="utf-8")), proc

    def test_the_grading_mint_posts_its_four_reads(self):
        seen, proc = self._mint('mint_ledger_token "unit-under-test"; echo "TOKEN=${BENCH_GITHUB_TOKEN}"')
        self.assertEqual(
            {
                "permissions": {
                    "issues": "read",
                    "pull_requests": "read",
                    "contents": "read",
                    "metadata": "read",
                }
            },
            json.loads(seen["data"]),
        )
        self.assertEqual("application/json", seen["content_type"])
        self.assertEqual("POST", seen["method"])
        self.assertIn("/app/installations/157029058/access_tokens", seen["url"])
        self.assertEqual("Bearer", seen["auth_scheme"])
        self.assertIn("TOKEN=ghs_minted", proc.stdout)

    def test_the_reset_mint_posts_one_repository_and_issues_write(self):
        seen, proc = self._mint(
            'tok="$(ledger_reset_token gke-agentic/kube-agents-evals-2-infra)"; echo "RESET=${tok}"'
        )
        self.assertEqual(
            {"repositories": ["kube-agents-evals-2-infra"], "permissions": {"issues": "write"}},
            json.loads(seen["data"]),
        )
        self.assertEqual("application/json", seen["content_type"])
        self.assertIn("RESET=ghs_minted", proc.stdout)

    def test_the_ids_come_from_the_environment_when_it_sets_them(self):
        seen, _ = self._mint(
            'mint_ledger_token "unit-under-test"',
            ids={"EVAL_LEDGER_APP_ID": "424242", "EVAL_LEDGER_INSTALLATION_ID": "515151"},
        )
        self.assertIn("/app/installations/515151/access_tokens", seen["url"])

    def test_the_ids_default_to_the_ledger_reader_app(self):
        """Step 0 (hack/ci-revalidate.sh) exports neither id and calls the
        module with a body alone, so what it mints with is the module's own
        default -- which test_verify_ci_pool_project holds to the verifier's
        and the harness's copies. mint_ledger_token itself logs the exported
        ids, so the step-0 shape is the module through _ledger_token_mint."""
        seen, _ = self._mint(
            'LEDGER_MINT_BODY="${LEDGER_GRADING_MINT_BODY}" _ledger_token_mint >/dev/null', ids={}
        )
        self.assertIn("/app/installations/157029058/access_tokens", seen["url"])

    def test_a_bodiless_mint_is_refused_rather_than_sent(self):
        # The endpoint's contract: no body, the installation's whole grant --
        # issues: write on every pool repository. A caller that forgets the
        # body must fail to mint, terminally, and never reach GitHub.
        _, proc = self._mint("_ledger_token_mint >/dev/null", expect_rc=_TERMINAL_RC)
        self.assertIn("LEDGER_MINT_BODY is empty; refusing to mint", proc.stderr)
        self.assertFalse(self.capture.exists(), "a bodiless mint reached the faked GitHub")
        self.assertNotEqual(_retryable_rc(), proc.returncode, "an empty body is not a transient fault")

    def test_the_mint_logs_the_installations_remaining_budget(self):
        """#6240: the budget the installation has left, read with the token
        just minted (GitHub does not charge /rate_limit) and kept on the
        mint's own line in the grading log, so a day of runs measures what
        one run spends of its shard."""
        _, proc = self._mint('mint_ledger_token "case rep 1"')
        self.assertTrue(self.budget_capture.exists(), "the budget read never reached the faked GitHub: " + proc.stderr)
        self.assertEqual("Bearer ghs_minted", json.loads(self.budget_capture.read_text(encoding="utf-8"))["auth"])
        logged = self.grading_log.read_text(encoding="utf-8")
        self.assertIn(
            "Ledger token (case rep 1): minted from App 4739812, installation 157029058, expires 2026-09-23T16:00:00Z; "
            "budget: 4321 of 5000 requests left this hour on installation 157029058, resets 2026-11-19T14:53:20Z",
            logged,
        )

    def test_a_refused_budget_read_costs_the_mint_nothing(self):
        _, proc = self._mint(
            'mint_ledger_token "case rep 1"; echo "TOKEN=${BENCH_GITHUB_TOKEN}"', env={"MINT_BUDGET_HTTP": "500"}
        )
        self.assertIn("TOKEN=ghs_minted", proc.stdout)
        logged = self.grading_log.read_text(encoding="utf-8")
        self.assertIn("Ledger token (case rep 1): minted from App 4739812, installation 157029058, expires 2026-09-23T16:00:00Z\n", logged)
        self.assertNotIn("budget:", logged)

    def test_the_budget_prefix_is_the_mint_modules(self):
        line = _extract(r"^LEDGER_BUDGET_PREFIX=[^\n]*$", "LEDGER_BUDGET_PREFIX")
        module = re.search(r'^LEDGER_BUDGET_PREFIX = "([^"]+)"$', _LEDGER_MINT.read_text(encoding="utf-8"), re.M)
        self.assertIsNotNone(module)
        self.assertEqual(module.group(1), line.split("=", 1)[1].strip('"'))


# A GitHub that refuses the mint: the HTTPError the test names (status,
# headers, body) is raised from urlopen, as urllib raises GitHub's own.
_FAKE_REFUSAL = textwrap.dedent(
    '''
    import email.message
    import io
    import json
    import os
    import urllib.error
    import urllib.request


    def _refusing_urlopen(request, timeout=None):
        spec = json.loads(os.environ["MINT_FAKE_REFUSAL"])
        headers = email.message.Message()
        for name, value in spec.get("headers", {}).items():
            headers[name] = value
        raise urllib.error.HTTPError(
            request.full_url, spec["code"], spec.get("reason", "Forbidden"), headers,
            io.BytesIO(spec.get("body", "").encode()),
        )


    urllib.request.urlopen = _refusing_urlopen
    '''
)


class LedgerMintRefusalTest(unittest.TestCase):
    """hack/ledger_token_mint.py's exit code for each kind of refusal, run for real.

    The code is the whole contract: the retryable one is retried and, run out,
    recorded as infrastructure; 1 is a refusal and grades MISSING, which blocks.
    GitHub answers a burst from one installation with a 403 it marks as a
    secondary rate limit (Retry-After, X-RateLimit-Remaining: 0, or a body
    naming the limit), which nothing has to fix; an unmarked 403 (a suspended
    installation) does, and stays terminal. The marks are the ones
    hack/ci_sweep_agent_pulls.py's is_rate_limited reads.
    """

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.key = self.tmp / "throwaway.pem"
        try:
            gen = subprocess.run(
                ["openssl", "genrsa", "-out", str(self.key), "2048"],
                capture_output=True,
                text=True,
                timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            )
        except FileNotFoundError:  # pragma: no cover - a machine without openssl
            self.skipTest("openssl is not on PATH, and the mint signs its JWT with it")
        if gen.returncode != 0:  # pragma: no cover - an openssl that cannot generate a key
            self.skipTest(f"openssl could not generate a throwaway key: {gen.stderr}")
        (self.tmp / "sitecustomize.py").write_text(_FAKE_REFUSAL, encoding="utf-8")

    def _rc(self, code, headers=None, body=""):
        proc = subprocess.run(
            ["python3", str(_LEDGER_MINT), str(_retryable_rc())],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            env=get_isolated_test_env(
                overrides={
                    "PYTHONPATH": str(self.tmp),
                    "EVAL_LEDGER_APP_KEY_FILE": str(self.key),
                    "LEDGER_MINT_BODY": '{"permissions": {"issues": "read"}}',
                    "MINT_FAKE_REFUSAL": json.dumps({"code": code, "headers": headers or {}, "body": body}),
                },
            ),
        )
        self.assertIn("GitHub answered HTTP %d" % code, proc.stderr)
        self.assertEqual("", proc.stdout, "a refused mint printed a token")
        return proc.returncode

    def test_a_secondary_rate_limit_body_is_transient(self):
        body = '{"message":"You have exceeded a secondary rate limit. Please wait a few minutes before you try again."}'
        self.assertEqual(_retryable_rc(), self._rc(403, body=body))

    def test_a_403_with_retry_after_is_transient(self):
        self.assertEqual(_retryable_rc(), self._rc(403, headers={"Retry-After": "60"}))

    def test_a_403_with_no_requests_remaining_is_transient(self):
        self.assertEqual(_retryable_rc(), self._rc(403, headers={"x-ratelimit-remaining": "0"}))

    def test_an_unmarked_403_is_terminal(self):
        body = '{"message":"This installation has been suspended"}'
        self.assertEqual(_TERMINAL_RC, self._rc(403, headers={"x-ratelimit-remaining": "4999"}, body=body))

    def test_a_marked_401_is_still_terminal(self):
        # The marks free a 403 only: a wrong PEM is a wrong PEM whatever else
        # the answer carries.
        self.assertEqual(_TERMINAL_RC, self._rc(401, headers={"Retry-After": "60"}, body="rate limit"))

    def test_a_429_and_a_500_are_transient(self):
        self.assertEqual(_retryable_rc(), self._rc(429))
        self.assertEqual(_retryable_rc(), self._rc(500))

    def test_the_marks_are_the_sweepers(self):
        # Two copies of one discriminator: the mint keeps its own so a
        # credential path imports nothing else from hack/, and this holds it to
        # hack/ci_sweep_agent_pulls.py's, which tests/test_ci_sweep_agent_pulls.py covers.
        sweeper = (_REPO_ROOT / "hack" / "ci_sweep_agent_pulls.py").read_text(encoding="utf-8")
        mint = _LEDGER_MINT.read_text(encoding="utf-8")
        for name in ("RATE_LIMIT_BODY_MARKERS", "RETRY_AFTER_HEADER", "RATELIMIT_REMAINING_HEADER"):
            line = re.search(r"^%s = .*$" % name, sweeper, re.M)
            self.assertIsNotNone(line, "the sweeper no longer defines %s" % name)
            self.assertIn(line.group(0), mint, "the mint's %s drifted from the sweeper's" % name)


class LedgerReaderSelectionTest(unittest.TestCase):
    """select_ledger_reader in hack/ci-eval-pr.sh: which ledger-reader App a
    run mints from, by the leased project's number (#6240).

    The pool's repositories are spread over copies of the App, listed in
    hack/eval/ledger-reader-apps.txt one per row, ten projects per App in
    number order ((number - 1) // LEDGER_READER_SHARD_SIZE). The rule has to agree with the verifier's
    (scripts/test_verify_ci_pool_project.py runs this function against it);
    here it is the shell's own behaviour: the pick, the key that goes with
    it, a one-line table meaning the single App of before, and the ways the
    job's mounts can disagree with the table.
    """

    # Three Apps, with the comments and blank lines the real file carries.
    _TABLE = textwrap.dedent(
        """\
        # shard 0
        1000 5000 secret-zero

        1001 5001 secret-one   # a trailing comment
        1002 5002 secret-two
        """
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        (self.tmp / "eval").mkdir()
        (self.tmp / "eval" / "ledger-reader-apps.txt").write_text(self._TABLE, encoding="utf-8")

    def _select(self, project, script_dir=None, **env):
        script = "\n".join(
            [
                "set -euo pipefail",
                f'SCRIPT_DIR="{script_dir or self.tmp}"',
                _extract(r"^readonly EVAL_LEDGER_READER_APPS_FILE=[^\n]*$", "EVAL_LEDGER_READER_APPS_FILE"),
                _extract(r"^readonly LEDGER_READER_SHARD_SIZE=\d+$", "LEDGER_READER_SHARD_SIZE"),
                _extract(r"^ledger_reader_shard\(\) \{.*?^\}", "ledger_reader_shard"),
                _extract(r"^select_ledger_reader\(\) \{.*?^\}", "select_ledger_reader"),
                f'select_ledger_reader "{project}"',
                'echo "APP=${EVAL_LEDGER_APP_ID:-} INST=${EVAL_LEDGER_INSTALLATION_ID:-} KEY=${EVAL_LEDGER_APP_KEY_FILE:-}"',
            ]
        )
        names = ("EVAL_LEDGER_APP_ID", "EVAL_LEDGER_INSTALLATION_ID", "EVAL_LEDGER_APP_KEY_FILE", "EVAL_LEDGER_APP_KEY_FILES")
        return subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            env=get_isolated_test_env(overrides=env, absent=[n for n in names if n not in env]),
        )

    def _picked(self, proc):
        self.assertEqual(0, proc.returncode, proc.stderr)
        return proc.stdout.strip().splitlines()[-1]

    def test_ten_projects_per_app_in_number_order_picks_the_app_and_its_key(self):
        keys = {"EVAL_LEDGER_APP_KEY_FILES": "/k/0.pem /k/1.pem /k/2.pem"}
        for project, shard in (
            ("kube-agents-evals", 0),
            ("kube-agents-evals-2", 0),
            ("kube-agents-evals-10", 0),
            ("kube-agents-evals-11", 1),
            ("kube-agents-evals-20", 1),
            ("kube-agents-evals-21", 2),
            ("kube-agents-evals-30", 2),
        ):
            with self.subTest(project=project):
                self.assertEqual(
                    f"APP=100{shard} INST=500{shard} KEY=/k/{shard}.pem",
                    self._picked(self._select(project, **keys)),
                )

    def test_a_multi_row_table_with_the_single_key_of_before_reads_through_the_first_app(self):
        """Merge day: the table has every row and the Prow job still exports
        EVAL_LEDGER_APP_KEY_FILE alone. A project on a later row reads through
        the first App, with its key, and a warning; nothing mints with another
        App's ids against the first App's key."""
        proc = self._select("kube-agents-evals-23", EVAL_LEDGER_APP_KEY_FILE="/etc/ledger-app-key/key.pem")
        self.assertEqual("APP=1000 INST=5000 KEY=/etc/ledger-app-key/key.pem", self._picked(proc))
        self.assertIn("WARNING: Ledger reader: kube-agents-evals-23 is on reader App 3 and the job mounted 1 key file(s)", proc.stderr)
        first = self._select("kube-agents-evals-7", EVAL_LEDGER_APP_KEY_FILE="/etc/ledger-app-key/key.pem")
        self.assertEqual("APP=1000 INST=5000 KEY=/etc/ledger-app-key/key.pem", self._picked(first))
        self.assertNotIn("WARNING", first.stderr)

    def test_a_blank_key_list_falls_back_to_the_single_key_file(self):
        """EVAL_LEDGER_APP_KEY_FILES set but blank (a templated list whose
        entries all expanded empty) is no list: the single key file stands,
        and a later App's project reads through the first App with the
        warning rather than minting its ids against the first App's key."""
        proc = self._select("kube-agents-evals-23", EVAL_LEDGER_APP_KEY_FILES="  ", EVAL_LEDGER_APP_KEY_FILE="/etc/ledger-app-key/key.pem")
        self.assertEqual("APP=1000 INST=5000 KEY=/etc/ledger-app-key/key.pem", self._picked(proc))
        self.assertIn("the job mounted 1 key file(s)", proc.stderr)

    def test_a_single_key_path_with_spaces_is_one_entry(self):
        proc = self._select("kube-agents-evals-7", EVAL_LEDGER_APP_KEY_FILE="/my keys/ledger app/key.pem")
        self.assertEqual("APP=1000 INST=5000 KEY=/my keys/ledger app/key.pem", self._picked(proc))
        self.assertNotIn("WARNING", proc.stderr)

    def test_a_project_past_the_tables_last_row_reads_through_the_first_app(self):
        """No row for the shard yet: the first App reads it, with a warning
        naming the App to register. scripts/test_verify_ci_pool_project.py
        keeps this a rollout state rather than a merged one."""
        proc = self._select("kube-agents-evals-31", EVAL_LEDGER_APP_KEY_FILES="/k/0.pem /k/1.pem /k/2.pem")
        self.assertEqual("APP=1000 INST=5000 KEY=/k/0.pem", self._picked(proc))
        self.assertIn("WARNING: Ledger reader: kube-agents-evals-31 is on reader App 4", proc.stderr)
        self.assertIn("has 3 row(s); reading through reader App 1", proc.stderr)
        self.assertIn("Register App 4 and append its row", proc.stderr)

    def test_the_shipped_table_is_the_single_app_of_before(self):
        """The first row of hack/eval/ledger-reader-apps.txt is the App of
        before: the first ten projects map to it, and EVAL_LEDGER_APP_KEY_FILE
        alone is the key list, so a Prow job that exports nothing new runs as
        it did on them. The ids are pinned here as literals: the verifier and
        the mint module's defaults are held to the same file by
        scripts/test_verify_ci_pool_project.py."""
        for project in ("kube-agents-evals", "kube-agents-evals-2", "kube-agents-evals-10"):
            with self.subTest(project=project):
                self.assertEqual(
                    "APP=4739812 INST=157029058 KEY=/etc/ledger-app-key/key.pem",
                    self._picked(self._select(
                        project,
                        script_dir=_CI_EVAL_PR.parent,
                        EVAL_LEDGER_APP_KEY_FILE="/etc/ledger-app-key/key.pem",
                    )),
                )

    def test_a_shard_whose_key_is_not_mounted_reads_through_the_first_app(self):
        """A row merged ahead of its Prow mount: the project on it falls back
        to the first App, whose installation still holds every repository
        until the rollout's last step, and the log says what is missing. A
        project whose key is mounted is untouched by the gap."""
        keys = {"EVAL_LEDGER_APP_KEY_FILES": "/k/0.pem /k/1.pem"}
        behind = self._select("kube-agents-evals-23", **keys)
        self.assertEqual("APP=1000 INST=5000 KEY=/k/0.pem", self._picked(behind))
        self.assertIn("WARNING: Ledger reader: kube-agents-evals-23 is on reader App 3 and the job mounted 2 key file(s)", behind.stderr)
        self.assertIn("reading through reader App 1", behind.stderr)
        covered = self._select("kube-agents-evals-13", **keys)
        self.assertEqual("APP=1001 INST=5001 KEY=/k/1.pem", self._picked(covered))
        self.assertNotIn("WARNING", covered.stderr)

    def test_a_tab_or_carriage_return_line_is_not_a_row(self):
        # An editor that leaves a tab, or a CRLF save, must not turn a blank
        # line into a shard; the verifier's parse skips such lines too.
        (self.tmp / "eval" / "ledger-reader-apps.txt").write_text(
            "1000 5000 secret-zero\n\t\n\r\n1001 5001 secret-one\n", encoding="utf-8"
        )
        self.assertEqual(
            "APP=1001 INST=5001 KEY=/k/1.pem",
            self._picked(self._select("kube-agents-evals-13", EVAL_LEDGER_APP_KEY_FILES="/k/0.pem /k/1.pem")),
        )

    def test_ids_from_the_environment_are_exported_for_the_mint(self):
        # Assigned without export by a shell that sourced the script, the ids
        # still have to reach the python mint, which reads the environment.
        script = "\n".join(
            [
                "set -euo pipefail",
                f'SCRIPT_DIR="{self.tmp}"',
                _extract(r"^readonly EVAL_LEDGER_READER_APPS_FILE=[^\n]*$", "EVAL_LEDGER_READER_APPS_FILE"),
                _extract(r"^readonly LEDGER_READER_SHARD_SIZE=\d+$", "LEDGER_READER_SHARD_SIZE"),
                _extract(r"^ledger_reader_shard\(\) \{.*?^\}", "ledger_reader_shard"),
                _extract(r"^select_ledger_reader\(\) \{.*?^\}", "select_ledger_reader"),
                "EVAL_LEDGER_APP_ID=424242",
                "EVAL_LEDGER_INSTALLATION_ID=515151",
                'select_ledger_reader kube-agents-evals-2 >/dev/null',
                "python3 -c 'import os; print(\"ENV=\" + os.environ.get(\"EVAL_LEDGER_APP_ID\", \"unset\") + \"/\" + os.environ.get(\"EVAL_LEDGER_INSTALLATION_ID\", \"unset\"))'",
            ]
        )
        proc = subprocess.run(
            ["bash", "-c", script],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            env=get_isolated_test_env(
                overrides={"EVAL_LEDGER_APP_KEY_FILE": "/mine/key.pem", "EVAL_LEDGER_APP_KEY_FILES": "/k/0.pem /k/1.pem /k/2.pem"},
                absent=["EVAL_LEDGER_APP_ID", "EVAL_LEDGER_INSTALLATION_ID"],
            ),
        )
        self.assertEqual(0, proc.returncode, proc.stderr)
        self.assertIn("ENV=424242/515151", proc.stdout)

    def test_an_empty_table_stops_the_run(self):
        (self.tmp / "eval" / "ledger-reader-apps.txt").write_text("# nothing yet\n", encoding="utf-8")
        proc = self._select("kube-agents-evals-3", EVAL_LEDGER_APP_KEY_FILE="/k/0.pem")
        self.assertEqual(1, proc.returncode)
        self.assertIn("names no ledger-reader App", proc.stderr)

    def test_without_a_key_the_ids_are_set_and_the_pat_stands(self):
        # A local run with no App key: the ids still name the shard (the
        # resets' messages print them) and the key stays unset, which is how
        # every mint knows to leave BENCH_GITHUB_TOKEN alone.
        self.assertEqual("APP=1002 INST=5002 KEY=", self._picked(self._select("kube-agents-evals-22")))

    def test_ids_from_the_environment_stand_with_their_key(self):
        proc = self._select(
            "kube-agents-evals-2",
            EVAL_LEDGER_APP_ID="424242",
            EVAL_LEDGER_INSTALLATION_ID="515151",
            EVAL_LEDGER_APP_KEY_FILE="/mine/key.pem",
            EVAL_LEDGER_APP_KEY_FILES="/k/0.pem /k/1.pem /k/2.pem",
        )
        self.assertEqual("APP=424242 INST=515151 KEY=/mine/key.pem", self._picked(proc))
        self.assertIn("from the environment", proc.stdout)


class LedgerMintContractTest(unittest.TestCase):
    """The two halves of the retry live in different languages.

    The shell decides what it retries; the python in hack/ledger_token_mint.py
    decides what is retryable. A literal written twice would let them drift
    into a mint that retries a wrong PEM three times, or reports a network
    blip as a credential fault.
    """

    def test_the_python_is_handed_the_retryable_code_rather_than_repeating_it(self):
        body = _extract(r"^_ledger_token_mint\(\) \{.*?^\}", "_ledger_token_mint")
        self.assertIn('python3 "${LEDGER_MINT_SCRIPT}" "${LEDGER_MINT_RETRYABLE}"', body)
        self.assertIn("retryable = int(sys.argv[1])", _LEDGER_MINT.read_text(encoding="utf-8"))

    def test_a_credential_answer_from_github_is_terminal(self):
        body = _LEDGER_MINT.read_text(encoding="utf-8")
        branch = re.search(r"except urllib\.error\.HTTPError.*?^except", body, re.S | re.M)
        self.assertIsNotNone(branch, "could not find the HTTPError branch")
        # Server-side and rate-limited answers (a 429, or a 403 marked as the
        # limit) retry; every other status, which is where 401, 404 and an
        # unmarked 403 live, exits terminally.
        self.assertIn("if exc.code >= 500 or exc.code == 429 or rate_limited_403(exc):", branch.group(0))
        self.assertIn("temporary(message)", branch.group(0))
        self.assertIn("sys.exit(message)", branch.group(0))

    def test_an_unreachable_api_is_retryable(self):
        body = _LEDGER_MINT.read_text(encoding="utf-8")
        branch = re.search(r"^except Exception as exc:.*?^print\(", body, re.S | re.M)
        self.assertIsNotNone(branch, "could not find the catch-all branch")
        self.assertIn("temporary(", branch.group(0))
        self.assertNotIn("sys.exit(", branch.group(0))

    def test_the_backoff_grows(self):
        # Three attempts 2s and 8s apart. A flat ladder would hit a rate limit
        # with the same spacing that produced it, and a longer one would sit
        # inside a unit that is holding both locks.
        body = _extract(r"^mint_ledger_token\(\) \{.*?^\}", "mint_ledger_token")
        self.assertIn("delay=2", body)
        self.assertIn("delay=$((delay * 4))", body)
        self.assertGreaterEqual(_attempts(), 2)


if __name__ == "__main__":
    unittest.main()

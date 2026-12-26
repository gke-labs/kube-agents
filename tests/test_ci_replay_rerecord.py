"""CI wiring of the replay re-record (EVAL_REPLAY_RERECORD).

The re-record job records, as the nightly does, only the cases presubmits
replay, so main's moved prompts reach the replay cache before the next night
(hack/replay-proxy/README.md, "Re-recording after main's prompts move"). Its
guards: a periodic only, with no pull-request ref; never beside the lane or
presubmit replay; it must resolve to record mode; the checkout must be on
main's history; and a collector not recording stops the run. The functions run
here as lifted from the shipped files, under bash.
"""

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_ci_replay_shadow as S  # noqa: E402
from _lift_shell import lift_function  # noqa: E402

_CI_ENV = S._CI_ENV
_CI_EVAL = S._CI_EVAL
_CI_DEPLOY = S._CI_DEPLOY
_BASH = shutil.which("bash")


def setUpModule():
    S.setUpModule()


def tearDownModule():
    S.tearDownModule()


def _rerecord(**overrides):
    """resolve_replay_shadow on the re-record job's settings: a periodic as the recorder, switch on."""
    settings = {"EVAL_REPLAY_RERECORD": "true", "EVAL_REPLAY_SHADOW": None, "JOB_TYPE": "periodic",
                "FAKE_GCLOUD_ACCOUNT": S._RECORDER, "JOB_NAME": "ci-kube-agents-replay-rerecord"}
    settings.update(overrides)
    return S._resolve(**settings)


class RerecordResolveTest(unittest.TestCase):
    def test_the_job_records_into_the_cache_as_a_trusted_nightly(self):
        values, err = _rerecord()
        self.assertEqual((values["rc"], values["active"], values["kind"], values["mode"], values["cache"]),
                         ("0", "true", "nightly", "record", "kube-agents-replay-cache"))
        self.assertEqual(err, "")

    def test_off_changes_nothing(self):
        for job in ({"JOB_TYPE": "periodic", "FAKE_GCLOUD_ACCOUNT": S._RECORDER},
                    {"JOB_TYPE": "presubmit", "PULL_NUMBER": "4700"}, {"EVAL_REPLAY_LANE": "true"}):
            before = S._resolve(**job)
            with self.subTest(**job):
                self.assertEqual(S._resolve(EVAL_REPLAY_RERECORD="false", **job), before)

    def test_a_switch_that_is_not_true_or_false_is_refused(self):
        for value in ("yes", "1", "True"):
            with self.subTest(value=value):
                values, err = _rerecord(EVAL_REPLAY_RERECORD=value)
                self.assertEqual((values["rc"], values["active"]), ("1", "false"))
                self.assertIn("must be true or false", err)

    def test_only_a_periodic_records(self):
        for overrides in ({"JOB_TYPE": "presubmit", "PULL_NUMBER": None}, {"JOB_TYPE": "postsubmit"},
                          {"JOB_TYPE": "batch"}, {"JOB_TYPE": None, "EVAL_REPLAY_SHADOW_JOB_KIND": "nightly"},
                          {"JOB_TYPE": "weird"}):
            with self.subTest(**overrides):
                values, err = _rerecord(**overrides)
                self.assertEqual((values["rc"], values["active"], values["mode"]), ("1", "false", "shadow"))
                self.assertIn("ERROR: EVAL_REPLAY_RERECORD=true runs only as a periodic", err)

    def test_only_the_job_fetch_keeps_out_of_every_night_runs_it(self):
        for name in ("ci-kube-agents-eval-nightly", "", None):
            with self.subTest(name=name):
                values, err = _rerecord(JOB_NAME=name)
                self.assertEqual((values["rc"], values["active"]), ("1", "false"))
                self.assertIn("runs only as ci-kube-agents-replay-rerecord", err)

    def test_any_pull_request_ref_is_refused(self):
        for ref in ("PULL_NUMBER", "PULL_BASE_REF", "PULL_BASE_SHA", "PULL_PULL_SHA", "PULL_REFS"):
            with self.subTest(ref=ref):
                values, err = _rerecord(**{ref: "4700"})
                self.assertEqual((values["rc"], values["active"]), ("1", "false"))
                self.assertIn(f"with {ref} set", err)

    def test_never_beside_presubmit_replay_or_the_lane(self):
        for overrides, says in (({"EVAL_REPLAY_PRESUBMIT": "true"}, "EVAL_REPLAY_PRESUBMIT=true"),
                                ({"EVAL_REPLAY_LANE": "true"}, "EVAL_REPLAY_LANE=true")):
            with self.subTest(**overrides):
                values, err = _rerecord(**overrides)
                self.assertEqual((values["rc"], values["active"]), ("1", "false"))
                self.assertIn(f"ERROR: EVAL_REPLAY_RERECORD=true with {says}", err)

    def test_settings_that_would_not_record_are_refused(self):
        for overrides, says in (({"EVAL_REPLAY_RECORD": "false"}, "EVAL_REPLAY_RECORD=false"),
                                ({"EVAL_REPLAY_SHADOW": "false"}, "EVAL_REPLAY_SHADOW=false"),
                                ({"EVAL_FRONT_DOOR": "session"}, "ERROR: EVAL_REPLAY_RERECORD=true with EVAL_FRONT_DOOR=session"),
                                ({"RC_COMMIT_SHA": "abc"}, "ERROR: EVAL_REPLAY_RERECORD=true on a release-candidate run")):
            with self.subTest(**overrides):
                values, err = _rerecord(**overrides)
                self.assertEqual((values["rc"], values["active"]), ("1", "false"))
                self.assertIn(says, err)

    def test_an_identity_that_would_not_record_is_refused_not_left_in_shadow(self):
        for overrides in ({"FAKE_GCLOUD_ACCOUNT": S._PROW_DEFAULT}, {"FAKE_GCLOUD_ACCOUNT": ""},
                          {"FAKE_GCLOUD_IMPERSONATE_SERVICE_ACCOUNT": "x@example.iam.gserviceaccount.com"}):
            with self.subTest(**overrides):
                values, err = _rerecord(**overrides)
                self.assertEqual((values["rc"], values["active"]), ("1", "false"))
                self.assertIn("resolves to shadow mode", err)

    def test_a_missing_tag_is_an_error_not_a_run_without_the_proxy(self):
        for overrides in ({"BUILD_ID": None}, {"PROJECT_ID": ""}):
            with self.subTest(**overrides):
                values, err = _rerecord(**overrides)
                self.assertEqual((values["rc"], values["active"]), ("1", "false"))
                self.assertIn("ERROR", err)


def _repo(tmp):
    """A repository with main (two commits) and a pull request's commit on top of the first."""
    repo = tmp / "repo"
    repo.mkdir()
    S._git(repo, "init", "-q", "-b", "main")
    (repo / "f").write_text("1\n")
    S._git(repo, "add", "-A")
    S._git(repo, "commit", "-q", "-m", "one")
    first = S._git(repo, "rev-parse", "HEAD")
    (repo / "f").write_text("2\n")
    S._git(repo, "commit", "-q", "-am", "two")
    tip = S._git(repo, "rev-parse", "HEAD")
    S._git(repo, "checkout", "-q", "-b", "pr", first)
    (repo / "g").write_text("pr\n")
    S._git(repo, "add", "-A")
    S._git(repo, "commit", "-q", "-m", "pull request")
    pr = S._git(repo, "rev-parse", "HEAD")
    S._git(repo, "checkout", "-q", "main")
    return repo, first, tip, pr


class RerecordCheckoutTest(unittest.TestCase):
    """check_replay_rerecord_checkout: HEAD on main's history, main as fetched, or an error."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo, self.first, self.tip, self.pr = _repo(self.tmp)
        self.fetches = self.tmp / "fetches"

    def _check(self, head, tip=None, switch="true"):
        S._git(self.repo, "checkout", "-q", "--detach", head)
        # The fetch is the network's: a stand-in prints the main it would have fetched.
        stub = textwrap.dedent(f"""\
            _replay_rerecord_main_tip() {{
              echo fetched >> {str(self.fetches)!r}
              [ -n "${{FAKE_MAIN_TIP:-}}" ] || return 1
              echo "${{FAKE_MAIN_TIP}}"
            }}
            """)
        script = ("set -euo pipefail\n" + S._lifted("check_replay_rerecord_checkout") + stub
                  + 'rc=0\ncheck_replay_rerecord_checkout "$1" || rc=$?\necho "rc=${rc}"\n')
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_CONFIG_NOSYSTEM": "1", "FAKE_MAIN_TIP": tip or ""}
        if switch is not None:
            env["EVAL_REPLAY_RERECORD"] = switch
        proc = subprocess.run([_BASH, "-c", script, "check", str(self.repo)], env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip().splitlines()[-1], proc.stdout + proc.stderr

    def test_mains_head_or_an_older_main_commit_passes(self):
        for head in (self.tip, self.first):
            with self.subTest(head=head):
                rc, out = self._check(head, tip=self.tip)
                self.assertEqual(rc, "rc=0", out)
                self.assertIn("is on main's history", out)

    def test_a_commit_off_mains_history_is_refused(self):
        rc, out = self._check(self.pr, tip=self.tip)
        self.assertEqual(rc, "rc=1")
        self.assertIn("is not on main's history", out)

    def test_main_that_cannot_be_fetched_is_refused(self):
        rc, out = self._check(self.tip, tip=None)
        self.assertEqual(rc, "rc=1")
        self.assertIn("could not fetch", out)
        rc, _ = self._check(self.tip, tip="not-a-sha")
        self.assertEqual(rc, "rc=1")

    def test_a_checkout_git_names_no_commit_for_is_refused_before_any_fetch(self):
        empty = self.tmp / "not-a-repo"
        empty.mkdir()
        script = ("set -euo pipefail\n" + S._lifted("check_replay_rerecord_checkout")
                  + f'_replay_rerecord_main_tip() {{ echo fetched >> {str(self.fetches)!r}; echo {self.tip}; }}\n'
                  + 'rc=0\ncheck_replay_rerecord_checkout "$1" || rc=$?\necho "rc=${rc}"\n')
        proc = subprocess.run([_BASH, "-c", script, "check", str(empty)],
                              env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "EVAL_REPLAY_RERECORD": "true",
                                   "GIT_CEILING_DIRECTORIES": str(self.tmp)},
                              capture_output=True, text=True, stdin=subprocess.DEVNULL)
        self.assertEqual(proc.stdout.strip().splitlines()[-1], "rc=1", proc.stderr)
        self.assertIn("git names no commit", proc.stderr)
        self.assertFalse(self.fetches.exists())

    def test_off_it_checks_and_fetches_nothing(self):
        for switch in (None, "false"):
            with self.subTest(switch=switch):
                rc, _ = self._check(self.pr, tip=None, switch=switch)
                self.assertEqual(rc, "rc=0")
        self.assertFalse(self.fetches.exists())

    def test_main_is_fetched_from_the_named_repository_not_the_checkouts_remotes(self):
        calls = self.tmp / "git-calls"
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "git").write_text(f'#!/usr/bin/env bash\necho "$*" >> {str(calls)!r}\n'
                                     '[ "$3" != rev-parse ] || echo ' + "a" * 40 + "\n")
        (bin_dir / "git").chmod(0o755)
        script = ("set -euo pipefail\n" + S._lifted("_replay_rerecord_main_tip") + '_replay_rerecord_main_tip /r\n')
        proc = subprocess.run([_BASH, "-c", script], env={"PATH": f"{bin_dir}:/usr/bin:/bin"}, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL)
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "a" * 40), proc.stderr)
        self.assertEqual(calls.read_text().splitlines(), [
            "-C /r fetch --quiet --no-tags https://github.com/gke-labs/kube-agents.git refs/heads/main",
            "-C /r rev-parse --verify --quiet FETCH_HEAD^{commit}"])


class RequireRecordingTest(unittest.TestCase):
    def _require(self, switch, pid, mode):
        script = ("set -euo pipefail\n" + S._lifted("require_replay_rerecord_recording")
                  + f'REPLAY_SHADOW_COLLECTOR_PID={pid!r}\nREPLAY_SHADOW_COLLECTOR_MODE={mode!r}\n'
                  + 'rc=0\nrequire_replay_rerecord_recording || rc=$?\necho "rc=${rc}"\n')
        env = {"PATH": "/usr/bin:/bin"}
        if switch is not None:
            env["EVAL_REPLAY_RERECORD"] = switch
        proc = subprocess.run([_BASH, "-c", script], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.strip(), proc.stderr

    def test_a_recording_collector_passes(self):
        self.assertEqual(self._require("true", "123", "record")[0], "rc=0")

    def test_a_collector_in_another_mode_or_none_stops_the_run(self):
        for pid, mode in (("123", "shadow"), ("", "record"), ("", "")):
            with self.subTest(pid=pid, mode=mode):
                rc, err = self._require("true", pid, mode)
                self.assertEqual(rc, "rc=1")
                self.assertIn("no collector runs in record mode", err)

    def test_off_it_asks_nothing(self):
        for switch in (None, "false"):
            with self.subTest(switch=switch):
                self.assertEqual(self._require(switch, "", "")[0], "rc=0")

    def test_the_collector_names_the_mode_it_started_in(self):
        start = lift_function("start_replay_shadow_collector", _CI_ENV.read_text(), _CI_ENV).splitlines()
        pid = start.index('  REPLAY_SHADOW_COLLECTOR_PID="$!"')
        self.assertEqual(start[pid + 1], '  REPLAY_SHADOW_COLLECTOR_MODE="${mode}"')


class RerecordCollectorTest(S._LifecycleBase):
    """The re-record's collector publishes as the nightly's, under the job's own name."""

    def test_it_records_and_publishes_under_its_job_name_and_the_checkouts_commit(self):
        self._fake_collector()
        body = ('start_replay_shadow_collector\necho "mode=${REPLAY_SHADOW_COLLECTOR_MODE}"\n'
                + S._AWAIT_ARGV + 'wait_replay_shadow_collector\n')
        proc = self._run(body, stop_wait=1, ARGV=str(self.argv), EVAL_REPLAY_RERECORD="true", EVAL_REPLAY_SHADOW=None,
                         FAKE_GCLOUD_ACCOUNT=S._RECORDER, FAKE_DEPLOYED="record", FAKE_DEPLOYED_KIND="nightly",
                         JOB_NAME="ci-kube-agents-replay-rerecord")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        argv = self._wait_for_argv()
        pairs = dict(zip(argv[::2], argv[1::2]))
        self.assertEqual((pairs["--mode"], pairs["--kind"], pairs["--publish-bucket"], pairs["--job-name"]),
                         ("record", "nightly", "kube-agents-replay-cache", "ci-kube-agents-replay-rerecord"))
        self.assertIn("mode=record", proc.stdout)


# ─── hack/ci-eval-pr.sh ──────────────────────────────────────────────────────

_MATRIX_START = 'case "${EVAL_REPLAY_RERECORD:-false}" in'


def _matrix_block():
    text = _CI_EVAL.read_text()
    start = text.index(_MATRIX_START)
    return text[start:text.index("\nesac\n", start) + len("\nesac\n")]


class RerecordMatrixTest(unittest.TestCase):
    """The re-record's matrix: the listed cases, from this checkout, each a presubmit case, once."""

    PRESUBMIT = ("./tasks/probe-a/task.yaml", "./tasks/probe-b/task.yaml", "./tasks/other/task.yaml")

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "hack" / "eval").mkdir(parents=True)
        self.cases = self.tmp / "hack" / "eval" / "replay-presubmit-cases.txt"
        self.cases.write_text("# listed\nprobe-a\nprobe-b  # why\n")

    def _matrix(self, checkout_rc=0, **env):
        text = _CI_EVAL.read_text()
        env_text = _CI_ENV.read_text()
        stubs = textwrap.dedent(f"""\
            check_replay_rerecord_checkout() {{ echo "CHECKOUT $1"; return {checkout_rc}; }}
            """)
        script = ("set -euo pipefail\n"
                  + S._constants(env_text, "REPLAY_PRESUBMIT_")
                  + 'readonly EVAL_PRESUBMIT_CASES_FILE="eval/presubmit-cases.txt"\n'
                  + lift_function("roster_entries", text, _CI_EVAL) + lift_function("list_has_line", text, _CI_EVAL)
                  + stubs + f"SCRIPT_DIR={str(self.tmp / 'hack')!r}\n"
                  + 'PRESUBMIT_ENTRIES="$(printf \'%s\\n\' ' + " ".join(self.PRESUBMIT) + ')"\n'
                  + 'TASKS=(${PRESUBMIT_ENTRIES})\nLANE_CASES_FILE="${LANE_CASES_FILE:-}"\nEVAL_FORGE="${EVAL_FORGE:-}"\n'
                  + _matrix_block() + 'printf "TASK %s\\n" "${TASKS[@]}"\n')
        full = {"PATH": "/usr/bin:/bin", "EVAL_TIER": "presubmit", "JOB_TYPE": "periodic"}
        for key, value in env.items():
            if value is None:
                full.pop(key, None)
            else:
                full[key] = value
        proc = subprocess.run([_BASH, "-c", script], env=full, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)
        tasks = [l.split(" ", 1)[1] for l in proc.stdout.splitlines() if l.startswith("TASK ")]
        return proc.returncode, tasks, proc.stdout + proc.stderr

    def test_off_the_matrix_is_untouched(self):
        for switch in (None, "false"):
            with self.subTest(switch=switch):
                rc, tasks, _ = self._matrix(EVAL_REPLAY_RERECORD=switch)
                self.assertEqual((rc, tasks), (0, list(self.PRESUBMIT)))

    def test_on_the_matrix_is_the_listed_cases_after_the_checkout_check(self):
        rc, tasks, out = self._matrix(EVAL_REPLAY_RERECORD="true")
        self.assertEqual((rc, tasks), (0, list(self.PRESUBMIT[:2])), out)
        self.assertIn(f"CHECKOUT {self.tmp / 'hack'}/..", out)
        self.assertIn("nothing is appended to the evidence store", out)

    def test_a_checkout_off_main_stops_it(self):
        rc, tasks, _ = self._matrix(checkout_rc=1, EVAL_REPLAY_RERECORD="true")
        self.assertEqual((rc, tasks), (1, []))

    def test_only_a_periodic_runs_it(self):
        for job_type in ("presubmit", "postsubmit", None):
            with self.subTest(job_type=job_type):
                rc, tasks, out = self._matrix(EVAL_REPLAY_RERECORD="true", JOB_TYPE=job_type)
                self.assertEqual((rc, tasks), (1, []))
                self.assertIn("runs only as a periodic", out)

    def test_another_lane_or_tier_beside_it_stops_it(self):
        for overrides in ({"EVAL_TIER": "nightly"}, {"EVAL_REPLAY_LANE": "true"}, {"EVAL_REPLAY_PRESUBMIT": "true"},
                          {"EVAL_FLEET_AUDIT_LANE": "true"}, {"EVAL_NIGHTLY_PART": "main-a"},
                          {"EVAL_REASONING_EFFORT": "high"}, {"EVAL_SLACK_LANE": "1"},
                          {"LANE_CASES_FILE": "/x/hack/eval/gitlab-cases.txt", "EVAL_FORGE": "gitlab"}):
            with self.subTest(**overrides):
                rc, tasks, out = self._matrix(EVAL_REPLAY_RERECORD="true", **overrides)
                self.assertEqual((rc, tasks), (1, []))
                self.assertIn("runs its own roster", out)

    def test_a_list_it_cannot_use_stops_it(self):
        for body, says in (("probe-a\nnot-presubmit\n", "is not in"), ("probe-a\nprobe-a\n", "listed twice"),
                           ("# none\n", "names no case"), ("probe a\n", "not a case id")):
            with self.subTest(body=body):
                self.cases.write_text(body)
                rc, tasks, out = self._matrix(EVAL_REPLAY_RERECORD="true")
                self.assertEqual((rc, tasks), (1, []))
                self.assertIn(says, out)

    def test_a_switch_that_is_not_true_or_false_stops_it(self):
        rc, _, out = self._matrix(EVAL_REPLAY_RERECORD="yes")
        self.assertEqual(rc, 1)
        self.assertIn("must be 'true' or 'false'", out)


class RerecordEvalWiringTest(unittest.TestCase):
    _MAIN_RUN_START = S.EvalWiringTest._MAIN_RUN_START
    _MAIN_RUN_END = S.EvalWiringTest._MAIN_RUN_END
    _main_run = S.EvalWiringTest._main_run

    def test_it_appends_nothing_to_the_evidence_store(self):
        self.assertEqual(self._main_run()[0], "true", "a GitHub periodic appends")
        self.assertEqual(self._main_run(EVAL_REPLAY_RERECORD="true")[0], "false")

    def test_it_publishes_no_dashboard(self):
        fn = lift_function("publish_eval_dashboard", _CI_EVAL.read_text(), _CI_EVAL)
        script = "set -euo pipefail\nSCRIPT_DIR=/nonexistent\n" + fn + "publish_eval_dashboard\n"
        env = {"PATH": "/usr/bin:/bin", "JOB_TYPE": "periodic", "EVAL_DASHBOARD_TARGET": "gs://d/e/",
               "EVAL_REPLAY_RERECORD": "true"}
        proc = subprocess.run([_BASH, "-c", script], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("eval-dashboard publish skipped: EVAL_REPLAY_RERECORD=true", proc.stdout)

    def test_it_arms_no_roster_case(self):
        text = _CI_EVAL.read_text()
        roster = text[text.index('while IFS= read -r NAME; do'):]
        roster = roster[: roster.index('done <<< "${BLOCKING_ROSTER_ENTRIES}"')]
        self.assertIn('if [ "${EVAL_REPLAY_RERECORD:-}" = "true" ]; then\n    continue\n  fi', roster)

    def test_the_matrix_is_chosen_after_the_lanes_and_before_the_fan_out(self):
        lines = _CI_EVAL.read_text().splitlines()
        lane = lines.index('case "${EVAL_REPLAY_LANE:-false}" in')
        rerecord = lines.index(_MATRIX_START)
        fan_out = next(i for i, l in enumerate(lines) if l.startswith("launch_units() {"))
        self.assertLess(lane, rerecord)
        self.assertLess(rerecord, fan_out)

    def test_a_collector_not_recording_stops_the_run_before_any_case(self):
        lines = _CI_EVAL.read_text().splitlines()
        start = lines.index('[ "${EVAL_REPLAY_LANE:-}" = "true" ] || start_replay_shadow_collector')
        require = lines.index("require_replay_rerecord_recording || exit 1")
        fan_out = next(i for i, l in enumerate(lines) if l.startswith("launch_units() {"))
        self.assertEqual(require, start + 2)
        self.assertLess(require, fan_out)

    def test_the_deploy_checks_the_checkout_before_anything_is_built(self):
        lines = _CI_DEPLOY.read_text().splitlines()
        resolve = lines.index("resolve_replay_shadow || exit 1")
        check = lines.index("check_replay_rerecord_checkout . || exit 1")
        self.assertLess(resolve, check)
        self.assertLess(check, lines.index("stage_replay_proxy_base . || exit 1"))


if __name__ == "__main__":
    unittest.main()

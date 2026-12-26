"""The fleet-audit lane (#7832): EVAL_FLEET_AUDIT_LANE=true appends
hack/eval/fleet-audit-lane-cases.txt to a nightly run's matrix, on an install
hack/ci-deploy.sh gives the fleet-audit profile, the AgentSchedule reconciler
and the cluster profile's `unattended` tier. hack/ci-env.sh turns it on for
the nightly's main-c shard and off everywhere else.

A lane case runs only where its install is, so the lane file shares no case
with the presubmit or nightly file, lists each case once, and names at least
one. The script's fleet_audit_lane_matrix holds those, and
scripts/eval_rosters.py reads the same file; ci-deploy.sh appends the
schedules switch at the next free operator env index.
"""

import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))

import eval_rosters  # noqa: E402
from _lift_shell import lift_function  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_EVAL = _ROOT / "hack" / "eval"
_CI_EVAL = _ROOT / "hack" / "ci-eval-pr.sh"
_CI_DEPLOY = _ROOT / "hack" / "ci-deploy.sh"
_BUILTINS = _ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_builtin_schedules.go"
# The onboarding row's own file: its name is defined there, not in the table's.
_ONBOARDING_BUILTIN = _ROOT / "k8s-operator" / "internal" / "controller" / "platformagent_builtin_onboarding.go"
_LANE = _EVAL / "fleet-audit-lane-cases.txt"
_PRESUBMIT = _EVAL / "presubmit-cases.txt"
_NIGHTLY = _EVAL / "nightly-cases.txt"
_ENTRY_RE = re.compile(r"^\./tasks/([^/]+)/task\.yaml$")
_SHELL_TIMEOUT_SECONDS = 30
#: One roster entry far past a pipe buffer (64 KiB on Linux).
_OVERSIZED_NAME = "y" * 400_000


def _run_matrix(lane, presubmit, nightly):
    text = _CI_EVAL.read_text()
    script = (lift_function("roster_entries", text, _CI_EVAL) + "\n"
              + lift_function("fleet_audit_lane_matrix", text, _CI_EVAL) + "\n"
              + 'set -euo pipefail\nfleet_audit_lane_matrix "$1" "$2" "$3"\n')
    return subprocess.run([shutil.which("bash"), "-c", script, "lane", str(lane), str(presubmit), str(nightly)],
                          capture_output=True, text=True, timeout=_SHELL_TIMEOUT_SECONDS)


class FleetAuditLaneMatrixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.presubmit = self.tmp / "presubmit.txt"
        self.nightly = self.tmp / "nightly.txt"
        self.presubmit.write_text("./tasks/a/task.yaml\n")
        self.nightly.write_text("# a comment\n./tasks/b/task.yaml\n")

    def lane(self, text):
        path = self.tmp / "lane.txt"
        path.write_text(text)
        return path

    def test_the_shipped_files_give_the_python_reader_s_cases(self):
        proc = _run_matrix(_LANE, _PRESUBMIT, _NIGHTLY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        names = [_ENTRY_RE.match(line).group(1) for line in proc.stdout.splitlines()]
        self.assertEqual(names, eval_rosters.fleet_audit_lane_cases())
        self.assertIn("fleet-audit-canary-shadow-run-stores-only", names)

    def test_a_lane_case_in_another_roster_is_refused(self):
        for shared in ("./tasks/a/task.yaml", "./tasks/b/task.yaml"):
            with self.subTest(shared=shared):
                proc = _run_matrix(self.lane(f"./tasks/c/task.yaml\n{shared}\n"), self.presubmit, self.nightly)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("runs here only", proc.stderr)
                self.assertEqual(proc.stdout, "")

    def test_a_case_listed_twice_is_refused(self):
        proc = _run_matrix(self.lane("./tasks/c/task.yaml\n./tasks/c/task.yaml\n"), self.presubmit, self.nightly)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("listed twice", proc.stderr)

    def test_a_shared_case_is_refused_however_long_the_other_roster_is(self):
        # The shared entry on the roster's first line, with far more than a
        # pipe buffer after it. A pipe into `grep -q` under pipefail reads
        # that match as absent every time: grep exits on the first line and
        # the producer dies of SIGPIPE on the rest.
        self.presubmit.write_text(f"./tasks/a/task.yaml\n./tasks/{_OVERSIZED_NAME}/task.yaml\n")
        proc = _run_matrix(self.lane("./tasks/a/task.yaml\n"), self.presubmit, self.nightly)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("runs here only", proc.stderr)

    def test_a_case_listed_twice_is_refused_however_long_the_lane_is(self):
        lane = f"./tasks/c/task.yaml\n./tasks/{_OVERSIZED_NAME}/task.yaml\n./tasks/c/task.yaml\n"
        proc = _run_matrix(self.lane(lane), self.presubmit, self.nightly)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("listed twice", proc.stderr)

    def test_an_empty_lane_is_refused(self):
        proc = _run_matrix(self.lane("# nothing yet\n\n"), self.presubmit, self.nightly)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("names no case", proc.stderr)

    def test_the_lane_s_order_is_kept(self):
        proc = _run_matrix(self.lane("./tasks/d/task.yaml # why\n./tasks/c/task.yaml\n"), self.presubmit, self.nightly)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), ["./tasks/d/task.yaml", "./tasks/c/task.yaml"])


# The steps that read the matrix for each case, in the script's order: a lane
# case appended after any of them would run without what it gives (the lane
# safeguards' copies, inject-lane-safeguards.yaml's github_writes guard among
# them; the requesting count; the stop-hook and writes-alone scans; main's
# grader read check) or be dropped by the split.
_MATRIX_READERS = (
    ("the lane safeguards' copies", "python -m kube_agents_bench.lane"),
    ("the requesting count", 'INJECT_LANE_REQUESTING="$(printf'),
    ("the stop-hook scan", "python -m kube_agents_bench.stop_hook"),
    ("the writes-alone scan", 'if ! WRITES_ALONE_CASES="$('),
    ("main's grader read check", "GRADER_CHECKED=()"),
    ("the nightly part's split, which keeps it", "NIGHTLY_PART_KEPT=()"),
)


def _assert_appended_before_the_matrix_readers(text, start):
    for what, marker in _MATRIX_READERS:
        assert marker in text, f"{marker!r} is gone from hack/ci-eval-pr.sh; update _MATRIX_READERS"
        assert start < text.index(marker), f"the fleet-audit lane must append before {what}"


def _lane_block():
    text = _CI_EVAL.read_text()
    start = text.index('EVAL_FLEET_AUDIT_LANE_CASES_FILE="${SCRIPT_DIR}/${EVAL_FLEET_AUDIT_LANE_CASES_REL}"')
    _assert_appended_before_the_matrix_readers(text, start)
    return text[start:text.index("\nesac\n", start) + 6]


def _run_block(env):
    """The script's real lane block, with its real helpers, under the script's
    own `set -euo pipefail`, and the variables the script has set by then."""
    text = _CI_EVAL.read_text()
    script = ("set -euo pipefail\n"
              + lift_function("roster_entries", text, _CI_EVAL) + "\n"
              + lift_function("fleet_audit_lane_matrix", text, _CI_EVAL) + "\n"
              + lift_function("check_case_entries", text, _CI_EVAL) + "\n"
              + f'SCRIPT_DIR="{_ROOT / "hack"}"\nBENCH_DIR="{_ROOT / "bench"}"\n'
              + f'PRESUBMIT_CASES_FILE="{_PRESUBMIT}"\nNIGHTLY_CASES_FILE="{_NIGHTLY}"\n'
              + 'EVAL_FLEET_AUDIT_LANE_CASES_REL="eval/fleet-audit-lane-cases.txt"\n'
              + 'TASKS=(./tasks/from-the-tier/task.yaml)\n'
              + _lane_block()
              + 'printf "%s\\n" "${TASKS[@]}"\n')
    base = {"PATH": "/usr/bin:/bin", "EVAL_TIER": "nightly", "LANE_CASES_FILE": "", "EVAL_FORGE": "github"}
    base.update(env)
    return subprocess.run([shutil.which("bash"), "-c", script], capture_output=True, text=True,
                          timeout=_SHELL_TIMEOUT_SECONDS, env=base)


class FleetAuditLaneBlockTest(unittest.TestCase):
    """The block as the main-c shard runs it, after the nightly part's split:
    the shard's cases are in TASKS, and the lane appends its own."""

    def test_the_lane_appends_its_cases_to_the_matrix(self):
        proc = _run_block({"EVAL_FLEET_AUDIT_LANE": "true"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if _ENTRY_RE.match(line)]
        self.assertEqual(lines[0], "./tasks/from-the-tier/task.yaml")
        self.assertEqual([_ENTRY_RE.match(line).group(1) for line in lines[1:]], eval_rosters.fleet_audit_lane_cases())
        self.assertIn("join the matrix", proc.stdout)

    def test_off_leaves_the_matrix_alone(self):
        for env in ({}, {"EVAL_FLEET_AUDIT_LANE": "false"}):
            with self.subTest(env=env):
                proc = _run_block(env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.splitlines(), ["./tasks/from-the-tier/task.yaml"])

    def test_the_lane_refuses_what_it_cannot_run_with(self):
        for env, why in (({"EVAL_TIER": "presubmit"}, "nightly tier"),
                         ({"LANE_CASES_FILE": "/x/gitlab-cases.txt"}, "EVAL_FORGE"),
                         ({"EVAL_REPLAY_LANE": "true"}, "EVAL_REPLAY_LANE")):
            with self.subTest(why=why):
                proc = _run_block({"EVAL_FLEET_AUDIT_LANE": "true", **env})
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("adds its cases to a nightly run", proc.stderr)

    def test_the_script_names_the_lane_file_the_block_is_run_with(self):
        self.assertIn('readonly EVAL_FLEET_AUDIT_LANE_CASES_REL="eval/fleet-audit-lane-cases.txt"\n', _CI_EVAL.read_text())
        self.assertEqual(_LANE, _ROOT / "hack" / "eval" / "fleet-audit-lane-cases.txt")

    def test_the_lane_appends_before_every_step_that_reads_the_matrix(self):
        text = _CI_EVAL.read_text()
        start = text.index('EVAL_FLEET_AUDIT_LANE_CASES_FILE="${SCRIPT_DIR}/${EVAL_FLEET_AUDIT_LANE_CASES_REL}"')
        _assert_appended_before_the_matrix_readers(text, start)

    def test_the_nightly_split_keeps_a_lane_case(self):
        # The lane appends before the split, so the split must keep its cases
        # in the part that runs the lane, or the cost dealing drops them.
        text = _CI_EVAL.read_text()
        split = text[text.index("NIGHTLY_PART_KEPT=()"):text.index("TASKS=(${NIGHTLY_PART_KEPT[@]+")]
        self.assertIn('grep -qxF -- "${ENTRY}" <<< "${FLEET_AUDIT_LANE_ENTRIES}"; then\n        ENTRY_PART="${EVAL_NIGHTLY_PART}"', split)

    def test_the_canary_is_infra_lock_exempt_like_its_siblings(self):
        text = _CI_EVAL.read_text()
        start = text.index("infra_lock_exempt() {")
        body = text[start:text.index("\n}\n", start) + 3]
        for name in eval_rosters.fleet_audit_lane_cases():
            proc = subprocess.run([shutil.which("bash"), "-c", body + f'\ninfra_lock_exempt "{name}"'],
                                  capture_output=True, text=True, timeout=_SHELL_TIMEOUT_SECONDS)
            self.assertEqual(proc.returncode, 0, f"{name} waits out a scheduled run in its stack's apply")

    def test_an_unknown_value_stops_the_eval(self):
        proc = _run_block({"EVAL_FLEET_AUDIT_LANE": "yes"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("must be 'true' or 'false'", proc.stderr)


class FleetAuditLaneDefaultTest(unittest.TestCase):
    """hack/ci-env.sh's default: on for the nightly's main-c shard, off for any
    other run, and an explicit value wins."""

    def _default(self, env):
        text = (_ROOT / "hack" / "ci-env.sh").read_text()
        start = text.index('readonly FLEET_AUDIT_LANE_PART="main-c"')
        block = text[start:text.index("export EVAL_FLEET_AUDIT_LANE\n", start) + len("export EVAL_FLEET_AUDIT_LANE\n")]
        proc = subprocess.run([shutil.which("bash"), "-c", "set -euo pipefail\n" + block + 'printf "%s" "${EVAL_FLEET_AUDIT_LANE}"'],
                              capture_output=True, text=True, timeout=_SHELL_TIMEOUT_SECONDS,
                              env={"PATH": "/usr/bin:/bin", **env})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_on_for_main_c_only(self):
        self.assertEqual(self._default({"EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": "main-c"}), "true")
        for env in ({}, {"EVAL_TIER": "nightly"}, {"EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": "main-e"},
                    {"EVAL_TIER": "presubmit", "EVAL_NIGHTLY_PART": "main-c"}, {"EVAL_TIER": "validated-capabilities"}):
            with self.subTest(env=env):
                self.assertEqual(self._default(env), "false")

    def test_an_explicit_value_wins(self):
        self.assertEqual(self._default({"EVAL_FLEET_AUDIT_LANE": "true"}), "true")
        self.assertEqual(self._default({"EVAL_FLEET_AUDIT_LANE": "false", "EVAL_TIER": "nightly", "EVAL_NIGHTLY_PART": "main-c"}), "false")


class FleetAuditLaneRosterTest(unittest.TestCase):
    def test_the_shipped_lane_shares_no_case_with_presubmit_or_nightly(self):
        lane = set(eval_rosters.fleet_audit_lane_cases())
        others = set(eval_rosters.presubmit_cases()) | set(eval_rosters.nightly_cases())
        self.assertFalse(lane & others, f"cases on the fleet-audit lane and another roster: {sorted(lane & others)}")

    def test_every_lane_case_exists(self):
        for name in eval_rosters.fleet_audit_lane_cases():
            with self.subTest(case=name):
                self.assertTrue((_ROOT / "bench" / "tasks" / name / "task.yaml").is_file())


class FleetAuditLaneDeployTest(unittest.TestCase):
    """ci-deploy.sh appends A2A_AGENT_SCHEDULES at the count of the operator
    env array's extraEnv names, which is the next index only while every entry
    is a name and a value at consecutive indices from 0."""

    def test_the_operator_env_array_is_name_value_pairs_from_zero(self):
        text = _CI_DEPLOY.read_text()
        start = text.index("A2A_OPERATOR_ENV_ARGS=(\n")
        body = text[start:text.index("\n)\n", start)]
        sets = re.findall(r'--set-string "operator\.extraEnv\[(\d+)\]\.(name|value)=', body)
        indices = sorted({int(i) for i, _ in sets})
        self.assertEqual(indices, list(range(len(indices))))
        for i in indices:
            self.assertEqual(sorted(k for j, k in sets if int(j) == i), ["name", "value"], f"extraEnv[{i}]")

    def test_the_lane_puts_the_schedules_switch_at_the_next_index_and_turns_on_the_profiles(self):
        # Run the real array and the lane's block, with the image variables
        # empty, and read back what the operator and helm would be given.
        text = _CI_DEPLOY.read_text()
        start = text.index("A2A_OPERATOR_ENV_ARGS=(\n")
        array = text[start:text.index("\n)\n", start) + 3]
        lane_start = text.index('EVAL_FLEET_AUDIT_LANE="${EVAL_FLEET_AUDIT_LANE:-false}"')
        lane = text[lane_start:text.index("\nesac\n", lane_start) + 6]
        script = (array + lane
                  + 'printf "%s\\n" "${A2A_OPERATOR_ENV_ARGS[@]}" > "$1"\n'
                  + 'printf "%s\\n" ${FLEET_AUDIT_LANE_HELM_SETS[@]+"${FLEET_AUDIT_LANE_HELM_SETS[@]}"} > "$2"\n')
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        names = len(re.findall(r'--set-string "operator\.extraEnv\[\d+\]\.name=', array))
        for value, want_lane in (("true", True), ("false", False)):
            with self.subTest(EVAL_FLEET_AUDIT_LANE=value):
                env_out, sets_out = tmp / f"env-{value}", tmp / f"sets-{value}"
                proc = subprocess.run([shutil.which("bash"), "-c", script, "deploy", str(env_out), str(sets_out)],
                                      capture_output=True, text=True, timeout=_SHELL_TIMEOUT_SECONDS,
                                      env={"PATH": "/usr/bin:/bin", "EVAL_FLEET_AUDIT_LANE": value})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                env_args = env_out.read_text().splitlines()
                helm_sets = sets_out.read_text().splitlines()
                if want_lane:
                    self.assertIn(f"operator.extraEnv[{names}].name=A2A_AGENT_SCHEDULES", env_args)
                    self.assertIn(f"operator.extraEnv[{names}].value=true", env_args)
                    self.assertIn("profiles.fleetAudit.enabled=true", helm_sets)
                    self.assertIn("profiles.cluster.allowedTiers={read,unattended}", helm_sets)
                    self.assertIn("platformAgent.schedules.overrides[0].name=compliance-audit-canary", helm_sets)
                    self.assertIn("platformAgent.schedules.overrides[0].suspend=true", helm_sets)
                    self.assertIn("platformAgent.schedules.overrides[1].name=fleet-consistency-drift-canary", helm_sets)
                    self.assertIn("platformAgent.schedules.overrides[1].suspend=true", helm_sets)
                    # Every built-in canary the operator renders with the profile is
                    # suspended, read from its table, so a new canary can't be missed.
                    suspended = {
                        m.group(2) for m in re.finditer(r"platformAgent\.schedules\.overrides\[(\d+)\]\.name=(\S+)", "\n".join(helm_sets))
                        if f"platformAgent.schedules.overrides[{m.group(1)}].suspend=true" in helm_sets
                    }
                    canaries = set(re.findall(r'CanaryName\s+=\s+"([a-z-]+)"\s*\+\s*builtinCanarySuffix',
                                              _BUILTINS.read_text() + _ONBOARDING_BUILTIN.read_text()))
                    self.assertTrue(canaries)
                    self.assertIn("onboarding", canaries)
                    self.assertEqual({c + "-canary" for c in canaries} - suspended, set())
                else:
                    self.assertFalse([a for a in env_args if "A2A_AGENT_SCHEDULES" in a])
                    self.assertEqual(helm_sets, [""] if helm_sets else [])

    def test_the_lane_turns_on_the_helpers_profile_and_suspends_its_canaries(self):
        # The helpers profile (#5622) is on for this lane, so its built-in rows render and a
        # case can fire one by run-now. Each helpers canary that renders with a cron is
        # suspended, as the audit canaries are, so a scheduled tick neither runs mid-shard
        # nor races a case's run-now. The weekday recap's canary is left out until the
        # operator renders it (#10067): an override naming a row the table doesn't hold is
        # OverrideUnknown.
        text = _CI_DEPLOY.read_text()
        start = text.index("A2A_OPERATOR_ENV_ARGS=(\n")
        array = text[start:text.index("\n)\n", start) + 3]
        lane_start = text.index('EVAL_FLEET_AUDIT_LANE="${EVAL_FLEET_AUDIT_LANE:-false}"')
        lane = text[lane_start:text.index("\nesac\n", lane_start) + 6]
        script = array + lane + 'printf "%s\\n" ${FLEET_AUDIT_LANE_HELM_SETS[@]+"${FLEET_AUDIT_LANE_HELM_SETS[@]}"} > "$1"\n'
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        out = tmp / "sets"
        proc = subprocess.run([shutil.which("bash"), "-c", script, "deploy", str(out)],
                              capture_output=True, text=True, timeout=_SHELL_TIMEOUT_SECONDS,
                              env={"PATH": "/usr/bin:/bin", "EVAL_FLEET_AUDIT_LANE": "true"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        helm_sets = out.read_text().splitlines()
        self.assertIn("profiles.helpers.enabled=true", helm_sets)
        # helpers-cluster too: a helper's cluster children run there (the stall
        # watch canary's scans, #11021).
        self.assertIn("profiles.helpersCluster.enabled=true", helm_sets)
        suspended = {
            m.group(2) for m in re.finditer(r"platformAgent\.schedules\.overrides\[(\d+)\]\.name=(\S+)", "\n".join(helm_sets))
            if f"platformAgent.schedules.overrides[{m.group(1)}].suspend=true" in helm_sets
        }
        controller = _BUILTINS.parent
        helpers_canaries = {
            "sa-role-watch-canary": ("platformagent_builtin_sa_role_watch.go", '"sa-role-watch" + builtinCanarySuffix'),
            "feedback-prompt-canary": ("platformagent_builtin_feedback_prompt.go", '"feedback-prompt" + builtinCanarySuffix'),
            "memory-dream-canary": ("platformagent_builtin_memory_dream.go", "memoryDreamName + builtinCanarySuffix"),
        }
        for name, (source, spelling) in helpers_canaries.items():
            with self.subTest(canary=name):
                self.assertIn(spelling, (controller / source).read_text())
                self.assertIn(name, suspended)
        self.assertIn('"eod-event-watcher-daily-report" + builtinCanarySuffix',
                      (controller / "platformagent_builtin_eod_report.go").read_text())
        self.assertNotIn("eod-event-watcher-daily-report-canary", suspended)
        # Tripwires for the two rows this list can't name yet. The recap's canary renders
        # once the operator detects the findings listener (#10067): that pull request adds
        # its suspend override here. memory-dream-canary becomes the live `memory-dream`
        # row once the repo watcher leaves the image's cron roster (#11068): that pull
        # request switches override [10] to `memory-dream`.
        self.assertIn("var findingsListenerRenderedStub = func() bool { return false }",
                      (controller / "platformagent_builtin_eod_report.go").read_text(),
                      "the recap's canary now renders: suspend eod-event-watcher-daily-report-canary on the fleet-audit lane")
        self.assertIn('\t"github-repo-watcher",\n', (controller / "platformagent_image_cron.go").read_text(),
                      "the repo watcher left the cron roster: memory-dream renders live, so the lane's override [10] must name memory-dream")
        indices = [int(m.group(1)) for m in re.finditer(r"platformAgent\.schedules\.overrides\[(\d+)\]\.name=", "\n".join(helm_sets))]
        self.assertEqual(sorted(indices), list(range(len(indices))))

    def test_an_unknown_value_stops_the_deploy(self):
        text = _CI_DEPLOY.read_text()
        lane_start = text.index('EVAL_FLEET_AUDIT_LANE="${EVAL_FLEET_AUDIT_LANE:-false}"')
        lane = "A2A_OPERATOR_ENV_ARGS=()\n" + text[lane_start:text.index("\nesac\n", lane_start) + 6]
        proc = subprocess.run([shutil.which("bash"), "-c", lane], capture_output=True, text=True,
                              timeout=_SHELL_TIMEOUT_SECONDS, env={"PATH": "/usr/bin:/bin", "EVAL_FLEET_AUDIT_LANE": "yes"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("must be 'true' or 'false'", proc.stderr)

    def test_the_install_command_takes_the_lane_s_sets(self):
        self.assertIn('${FLEET_AUDIT_LANE_HELM_SETS[@]+"${FLEET_AUDIT_LANE_HELM_SETS[@]}"}', _CI_DEPLOY.read_text())

if __name__ == "__main__":
    unittest.main()

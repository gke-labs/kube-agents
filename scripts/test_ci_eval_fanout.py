"""The eval fan-out's scheduler is model-free shell, so it is testable here.

`hack/ci-eval-pr.sh` launches one background unit per (task, repetition) and
serializes the collisions with four mkdir mutexes (task, state, stream, infra). Three properties carry the
correctness of that scheme and each is exercised against the REAL text lifted
out of the script, in the same style as test_ci_eval_trap.py:

  - the lock deadline: a holder that died without releasing must convert into
    a loud per-unit failure, never a silent spin `wait` can outlast;
  - lock mutual exclusion: two contenders never hold one lock at once;
  - queue order: case by case, cost-descending, each case's repetitions
    together, so a deadline-cut night keeps whole cases (#3939); launch_units
    holds a unit back while its task runs, so no lane parks on the task lock
    (the 2026-08-31 pool run paid two of four lanes for twelve minutes that
    way).

The run-directory recovery regex is pinned too: it is what replaced the
directory-set diff that could not tell concurrent siblings apart.

Since the per-case grading moved into the fan-out (#1491: a deadline-cut
night must still record every case that finished), a fourth property joins
them: the unit that brings a case's repetition count to EVAL_REPETITIONS --
and only that unit -- grades and records the case, and a repetition that gave
up on its lock leaves the case for the loop after the fan-out.
"""

import os
import pathlib
import re
import subprocess
import tempfile
import unittest

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "hack" / "ci-eval-pr.sh"


def lifted(name: str) -> str:
    """A top-level shell function as written, lifted from the script."""
    src = SCRIPT.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\(\) \{{.*?^\}}$|^{name}\(\) \{{[^\n]*\}}$", src, re.DOTALL | re.MULTILINE)
    if match is None:  # pragma: no cover - a rename should say so loudly
        raise AssertionError(f"{name}() not found in {SCRIPT}")
    return match.group(0)


def lifted_constant(name: str) -> str:
    """A `readonly NAME=...` line as written, lifted from the script: the
    function under test reads it, and a stub would hide a rename."""
    src = SCRIPT.read_text(encoding="utf-8")
    match = re.search(rf"^readonly {name}=.*$", src, re.MULTILINE)
    if match is None:  # pragma: no cover - a rename should say so loudly
        raise AssertionError(f"readonly {name} not found in {SCRIPT}")
    return match.group(0)


def run_bash(body: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", "set -uo pipefail\n" + body],
        capture_output=True,
        text=True,
        check=False,
    )


class EvalLogDirTest(unittest.TestCase):
    """EVAL_LOG_DIR is absolute and exists once the script's top has run: the
    write runs in a subshell that cds into BENCH_DIR, the reads do not."""

    def setup_lines(self) -> str:
        src = SCRIPT.read_text(encoding="utf-8")
        match = re.search(r'^EVAL_LOG_DIR="\$\{EVAL_LOG_DIR:-/tmp\}"\n.*?^readonly EVAL_LOG_DIR$', src, re.DOTALL | re.MULTILINE)
        self.assertIsNotNone(match, "the EVAL_LOG_DIR setup block moved or changed shape")
        return match.group(0)

    def test_a_relative_directory_is_created_and_made_absolute(self):
        with tempfile.TemporaryDirectory() as cwd:
            out = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + self.setup_lines() + '\necho "${EVAL_LOG_DIR}"'],
                cwd=cwd, env={**os.environ, "EVAL_LOG_DIR": "logs", "CDPATH": ""},
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            self.assertEqual(os.path.realpath(os.path.join(cwd, "logs")), os.path.realpath(out))
            self.assertTrue(os.path.isabs(out))
            self.assertTrue(os.path.isdir(out))

    def test_cdpath_does_not_redirect_a_relative_directory(self):
        with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryDirectory() as elsewhere:
            os.mkdir(os.path.join(elsewhere, "logs"))
            out = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + self.setup_lines() + '\necho "${EVAL_LOG_DIR}"'],
                cwd=cwd, env={**os.environ, "EVAL_LOG_DIR": "logs", "CDPATH": elsewhere},
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertEqual(1, len(out.splitlines()), out)
            self.assertEqual(os.path.realpath(os.path.join(cwd, "logs")), os.path.realpath(out.strip()))

    def test_unset_keeps_tmp(self):
        env = {k: v for k, v in os.environ.items() if k != "EVAL_LOG_DIR"}
        out = subprocess.run(
            ["bash", "-c", "set -euo pipefail\n" + self.setup_lines() + '\necho "${EVAL_LOG_DIR}"'],
            env=env, capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(os.path.realpath("/tmp"), os.path.realpath(out))

    def test_a_path_ending_in_a_newline_resolves_to_the_directory_mkdir_made(self):
        # A plain substitution strips the newline and names "logs", which was
        # never created, or names an unrelated "logs" that exists (#3394). cd
        # drops a trailing "/" or "/.", so those values end pwd's path in a
        # newline too. Values stay relative, so a regression writes inside cwd.
        for value in ("logs\n", "logs\n/", "logs\n/."):
            for existing in ([], ["logs"]):
                with self.subTest(value=value, existing=existing), tempfile.TemporaryDirectory() as cwd:
                    for name in existing:
                        os.mkdir(os.path.join(cwd, name))
                    out = subprocess.run(
                        ["bash", "-c", "set -euo pipefail\n" + self.setup_lines() + '\nprintf "%s" "${EVAL_LOG_DIR}"'],
                        cwd=cwd, env={**os.environ, "EVAL_LOG_DIR": value, "CDPATH": ""},
                        capture_output=True, text=True, check=True,
                    ).stdout
                    self.assertEqual(os.path.realpath(os.path.join(cwd, "logs\n")), os.path.realpath(out))
                    self.assertTrue(os.path.isdir(out))


class LockTest(unittest.TestCase):
    def test_a_dead_holders_lock_fails_the_contender_loudly(self):
        # Pre-create the lock dir and never release it: the acquire must give
        # up at its deadline with a diagnosis, not spin forever.
        body = "\n".join(
            [
                lifted("lock_acquire"),
                'd="$(mktemp -d)/lock"',
                'mkdir "$d"',
                'if lock_acquire "$d" 6; then echo ACQUIRED; else echo GAVE_UP; fi',
            ]
        )
        result = run_bash(body)
        self.assertIn("GAVE_UP", result.stdout)
        self.assertIn("holder likely died", result.stderr)

    def test_two_contenders_never_hold_the_lock_at_once(self):
        body = "\n".join(
            [
                lifted("lock_acquire"),
                lifted("lock_release"),
                'd="$(mktemp -d)"',
                "worker() {",
                '  lock_acquire "$d/lock" 60 || return 1',
                '  echo "ENTER $1" >> "$d/events"',
                "  sleep 1",
                '  echo "LEAVE $1" >> "$d/events"',
                '  lock_release "$d/lock"',
                "}",
                "worker a & worker b &",
                "wait",
                'cat "$d/events"',
            ]
        )
        result = run_bash(body)
        events = result.stdout.split()
        # Sequence must be ENTER x, LEAVE x, ENTER y, LEAVE y — never nested.
        self.assertEqual(events[0], "ENTER")
        self.assertEqual(events[2], "LEAVE")
        self.assertEqual(events[1], events[3], "a holder was preempted mid-critical-section")
        self.assertEqual(events[4], "ENTER")
        self.assertNotEqual(events[1], events[5])


class QueueOrderTest(unittest.TestCase):
    def queue(self, reps: int, block: str = "UNIT_QUEUE", requesting: str = "", deferred: str = "", own_reps: str = "") -> list[tuple[int, int, int]]:
        src = SCRIPT.read_text(encoding="utf-8")
        match = re.search(rf'^{block}="\$\(\n.*?^\)"$', src, re.DOTALL | re.MULTILINE)
        if match is None:  # pragma: no cover
            raise AssertionError(f"{block} block not found in {SCRIPT}")
        body = "\n".join(
            [
                lifted("unit_cost_hint"),
                # The queue leaves out the cases that request a pull request
                # (the inject lane's second phase); with the list unset every
                # task is in this queue, as on the api lane.
                lifted("unit_phase"),
                lifted("case_repetitions"),
                lifted("first_queued_rep"),
                # own_reps stands in for a case_repetitions that gives one case
                # its own count ("name=count").
                (f'case_repetitions() {{ if [ "$1" = "{own_reps.split("=")[0]}" ]; then echo {own_reps.split("=")[-1]}; '
                 'else echo "${EVAL_REPETITIONS}"; fi; }') if own_reps else "",
                f"EVAL_REPETITIONS={reps}",
                f'INJECT_LANE_REQUESTING="{requesting}"',
                f'DEFERRED_CASES="{deferred}"',
                # compliance carries a 1000 hint, the probe 200: order within a
                # repetition must be cost-descending.
                'TASKS=("t/reliability-pdb-probe/task.yaml" "t/compliance-rbac-overgrant/task.yaml")',
                'TASK_NAMES=(reliability-pdb-probe compliance-rbac-overgrant)',
                match.group(0),
                f'printf "%s\\n" "${{{block}}}"',
            ]
        )
        result = run_bash(body)
        rows = []
        for line in result.stdout.splitlines():
            if line.strip():
                rep, cost, idx = line.split()
                rows.append((int(rep), int(cost), int(idx)))
        return rows

    def test_a_deferred_case_leaves_the_first_phase_for_its_own_queue(self):
        # #5570: compliance (index 1) deferred, as deferred_cases_for_matrix would name it.
        first = self.queue(reps=3, deferred="compliance-rbac-overgrant")
        self.assertEqual([(r, i) for r, _, i in first], [(1, 0), (2, 0), (3, 0)])
        own = self.queue(reps=3, block="UNIT_QUEUE_DEFERRED", deferred="compliance-rbac-overgrant")
        self.assertEqual([(r, i) for r, _, i in own], [(1, 1), (2, 1), (3, 1)])
        self.assertEqual(self.queue(reps=3, block="UNIT_QUEUE_DEFERRED"), [])

    def test_case_major_cost_descending_then_rep_ascending(self):
        rows = self.queue(reps=3)
        self.assertEqual(len(rows), 6)
        # Every repetition of a case precedes the next case's first (#3939), so
        # a deadline kill leaves whole cases graded; the expensive case first.
        # launch_units, not the queue, keeps a task's next repetition from
        # launching while its last still runs.
        self.assertEqual([(r, i) for r, _, i in rows], [(1, 1), (2, 1), (3, 1), (1, 0), (2, 0), (3, 0)])
        self.assertGreater(rows[0][1], rows[3][1])

    def test_the_writers_queue_is_case_major_too(self):
        # The second phase runs one unit at a time, so its queue order alone
        # decides what a cut-off writers night keeps.
        rows = self.queue(reps=3, block="UNIT_QUEUE_WRITERS", requesting="reliability-pdb-probe,compliance-rbac-overgrant")
        self.assertEqual([(r, i) for r, _, i in rows], [(1, 1), (2, 1), (3, 1), (1, 0), (2, 0), (3, 0)])


    def test_a_writer_with_its_own_repetitions_launches_that_many(self):
        # #9676: the writers queue counted EVAL_REPETITIONS while the launch line
        # and grading counted case_repetitions, so a writer given 5 launched 3
        # under "rep 1/5".
        rows = self.queue(reps=3, block="UNIT_QUEUE_WRITERS", requesting="reliability-pdb-probe,compliance-rbac-overgrant",
                          own_reps="compliance-rbac-overgrant=5")
        self.assertEqual([(r, i) for r, _, i in rows], [(1, 1), (2, 1), (3, 1), (4, 1), (5, 1), (1, 0), (2, 0), (3, 0)])


class DelegationCeilingTest(unittest.TestCase):
    """The full-audit units wait longer for their delegated worker (#1683).

    The nightly of 2026-09-16 cut three audits at the global 2700s ceiling
    after their ledgers were written. The ceiling is per unit, decided by
    name beside the cost hint, and exported inside the unit's own subshell.
    It stops at 3000s because the ledger read token minted before the bench
    lives one hour and the verifier reads GitHub with it last.
    """

    def ceiling(self, name: str, inherited: str | None) -> str:
        env = "" if inherited is None else f'export AGENT_DELEGATION_TIMEOUT="{inherited}"'
        body = "\n".join([lifted("unit_delegation_timeout"), env, f'unit_delegation_timeout "{name}"'])
        return run_bash(body).stdout.strip()

    def test_the_audit_units_get_3000s_inside_the_tokens_hour(self):
        for name in (
            "compliance-rbac-overgrant",
            "obtainability-planted-pdb",
            "stockout-pinned-pool",
            "upgrade-readiness-lagging-cluster",
            "consistency-drift-outlier",
            "fleet-cost-idle-pool",
            "upgrades-audit-reports-upgrade-blocked",
            "gce-startup-script-failure",
            "gce-rotated-console-notes",
            "networking-world-open-ingress",
            "networking-audit-sop-run-publishes-the-ledger",
            "networking-health-check-shadowed",
            "networking-health-check-shadowed-partial",
            "networking-health-check-shadowed-destination",
            "networking-shared-vpc-host-subnet-exhaustion",
            "networking-shared-vpc-host-read",
            "networking-orphaned-cluster-firewall-rule",
            "networking-service-owned-firewall-rules",
            "networking-orphaned-service-firewall-rule",
            "stockout-shared-reservation-consumers",
            "stockout-shared-reservation-owner-reference",
            "stockout-shared-reservation-consumer-remediation",
            "obtainability-pdb-kustomize-overlay",
            "fleet-audit-manifest-fix-names-stalled-config-connector",
        ):
            with self.subTest(unit=name):
                self.assertEqual(self.ceiling(name, "2700"), "3000")
                # The one-hour ledger token bounds it: leave at least 600s of
                # the hour for startup, the opening turn, settle and the read.
                self.assertLessEqual(int(self.ceiling(name, "2700")), 3600 - 600)

    def test_every_other_unit_inherits_the_global_ceiling(self):
        self.assertEqual(self.ceiling("capacity-pinned-pool-probe", "2700"), "2700")
        # And the harness's own default when nothing was exported at all.
        self.assertEqual(self.ceiling("capacity-pinned-pool-probe", None), "1800")

    def test_the_unit_exports_its_own_ceiling_before_launching_the_bench(self):
        unit = lifted("run_one_unit")
        # Assigned, then exported (SC2155: an `export X="$(...)"` masks the
        # command's exit status).
        export = (
            'AGENT_DELEGATION_TIMEOUT="$(unit_delegation_timeout "${name}")"\n'
            "  export AGENT_DELEGATION_TIMEOUT"
        )
        self.assertIn(export, unit)
        # Exported before the bench runs, not after it: the position is the
        # whole point of the line.
        self.assertLess(unit.index(export), unit.index("uv run devops-bench"))

    def test_the_task_lock_wait_outlasts_the_units_ceiling(self):
        # A same-task repetition waits on the task lock for the holder's whole
        # unit. With a 3000s ceiling, a fixed 1800s wait would make it give
        # up while the holder was still legitimately running.
        # And on a stream another case in the run also writes, the holder
        # waits its turn on the stream lock first, so the wait is that figure
        # times the cases on the stream (stream_case_count), plus the infra
        # queue the stream's stack-bearing cases may hold it through
        # (stream_stack_wait); a case alone on its stream, or writing none,
        # keeps the single-unit figure -- plus one INFRA_LOCK_DEADLINE when it
        # writes none and carries a stack, since its previous rep holds the
        # task lock while queued on lock-infra. The in-flight grace a
        # ledger-writing unit may spend before its run is in the per-case
        # figure too, so a holder that spends it does not push its waiter past
        # the deadline, and so is the wait for a run the install started on
        # the unit's streams (wait_platform_runs).
        unit = lifted("run_one_unit")
        deadline = 'lock_deadline="$(stream_lock_deadline "${name}" "${audit_id}" "${streams}")"'
        ledgerless_stack = (
            'if [ -z "${audit_id}" ] && [ -n "${has_stack}" ]; then\n'
            "    lock_deadline=$(( lock_deadline + INFRA_LOCK_DEADLINE ))\n"
            "  fi"
        )
        self.assertIn(deadline, unit)
        self.assertIn(ledgerless_stack, unit)
        grace = re.search(r"^readonly EVAL_INFLIGHT_GRACE_SECONDS=\d+$", SCRIPT.read_text(encoding="utf-8"), re.M)
        self.assertIsNotNone(grace)
        allowance = re.search(r"^readonly UNIT_LOCK_ALLOWANCE_SECONDS=\d+$", SCRIPT.read_text(encoding="utf-8"), re.M)
        self.assertIsNotNone(allowance)
        run_wait = re.search(r"^readonly EVAL_PLATFORM_RUN_WAIT_SECONDS=\d+$", SCRIPT.read_text(encoding="utf-8"), re.M)
        self.assertIsNotNone(run_wait)
        self.assertIn('lock_acquire "${STATE_DIR}/lock-task-${name}" "${lock_deadline}"', unit)
        computed = deadline + "; " + ledgerless_stack + '; echo "${lock_deadline}"'
        body = "\n".join(
            [
                lifted("unit_delegation_timeout"),
                lifted("stream_lock_deadline"),
                grace.group(0),
                allowance.group(0),
                run_wait.group(0),
                'export AGENT_DELEGATION_TIMEOUT="2700"',
                "INFRA_LOCK_DEADLINE=900",
                'stream_case_count() { echo "${CASES_ON_STREAM}"; }',
                'stream_stack_wait() { echo "${STACK_WAIT:-0}"; }',
                "stream_note_count() { echo 1; }",
                "CASES_ON_STREAM=1 STACK_WAIT=0 name=compliance-rbac-overgrant audit_id=compliance-audit streams=compliance-audit has_stack=\n" + computed,
                "CASES_ON_STREAM=1 STACK_WAIT=0 name=capacity-pinned-pool-probe audit_id= streams= has_stack=\n" + computed,
                "CASES_ON_STREAM=2 STACK_WAIT=0 name=consistency-drift-outlier audit_id=fleet-consistency-drift streams=fleet-consistency-drift has_stack=\n" + computed,
                "CASES_ON_STREAM=1 STACK_WAIT=900 name=compliance-rbac-overgrant audit_id=compliance-audit streams=compliance-audit has_stack=1\n" + computed,
                "CASES_ON_STREAM=1 STACK_WAIT=0 name=capacity-pinned-pool-probe audit_id= streams= has_stack=1\n" + computed,
            ]
        )
        self.assertEqual(run_bash(body).stdout.split(), ["12600", "5100", "25200", "13500", "6000"])


class PerCaseGradingTest(unittest.TestCase):
    """A case is graded by the unit that finishes its last repetition.

    run_one_unit writes its state files while it still holds the task lock
    and counts them there, so exactly one repetition sees the count reach
    EVAL_REPETITIONS; finish_case then grades under one grading lock, appends
    the block to the grading artifact with a pointer line in the job log, and
    marks the case `.graded` only when the
    grading produced its JSON. The loop after the fan-out grades what has no
    sentinel and the record step passes the manifest that keeps a case from
    being appended twice.
    """

    UNIT_STUBS = """
_now_ms() { date +%s000; }
lock_acquire() { mkdir "$1" 2>/dev/null; }
lock_release() { rmdir "$1" 2>/dev/null || true; }
mint_ledger_token() { return 0; }
unit_delegation_timeout() { echo 1800; }
ledger_audit_id_for_task() { echo ""; }
task_streams() { ledger_audit_id_for_task "$1"; }
stream_lock_deadline() { echo 1; }
release_streams() { local s; for s in $1; do lock_release "${STATE_DIR}/lock-stream-${s}"; done; }
stream_case_count() { echo 1; }
stream_stack_wait() { echo 0; }
unit_state_lock() { :; }
release_state_lock() { :; }
infra_lock_exempt() { return 1; }
_ts_lines() { cat; }
uv() { echo "ran 1 task(s); results: /tmp/fake/run_${rep}/results.json"; }
finish_case() { echo "FINISH_CASE $2 after rep ${rep}"; }
STATE_DIR="$(mktemp -d)"; ARTIFACT_DIR="$(mktemp -d)"; BENCH_DIR=/tmp
# A private log directory, so runs that share the machine do not share rep logs.
EVAL_LOG_DIR="$(mktemp -d)"
EVAL_REPETITIONS=3; INFRA_LOCK_DEADLINE=1; EVAL_INFLIGHT_GRACE_SECONDS=300
release_inflight_note() { :; }
EVAL_CLUSTER_NAME=c; EVAL_DEFAULT_LOCATION=l; SEEDED_TASK_CLUSTER=; SEEDED_TASK_LOCATION=
"""

    def run_reps(self, extra: str = "", after: str = "") -> subprocess.CompletedProcess:
        body = "\n".join([
            # The one constant the unit reads from the script's top: the base
            # of its per-unit inject port.
            lifted_constant("EVAL_INJECT_LOCAL_PORT_BASE"),
            # The names the opening turn's timing and the reply's shape
            # are copied in under.
            lifted_constant("EVAL_TIMING_FILE"),
            lifted_constant("EVAL_SHAPE_FILE"),
            lifted_constant("EVAL_RUN_TAG_FILE"),
            lifted_constant("EVAL_WORKER_MEMORY_FILE"),
            lifted_constant("EVAL_PRIOR_PRS_FILE"),
            lifted_constant("EVAL_SCRATCH_READS_FILE"),
            # The unit resolves the task file it hands the bench through
            # this helper (the inject lane's copy, or the file under
            # bench/tasks/); with no lane directory set it is the identity.
            lifted("unit_task_path"),
            # The count of finished repetitions the unit reads under its
            # task lock, and the unwinding its skip paths share.
            lifted("finished_rep_count"),
            lifted("case_repetitions"),
            lifted("skip_unit"),
            # What the unit does when the install is gone (#3129): the code
            # wait_platform_runs returns for it and the marker that latches it.
            lifted_constant("EVAL_GATEWAY_GONE_RC"),
            lifted_constant("EVAL_INSTALL_GONE_MARKER"),
            lifted("run_one_unit"),
            self.UNIT_STUBS,
            extra,
            'for rep in 1 2 3; do run_one_unit ./tasks/x/task.yaml case-x "${rep}" "" "" "${rep}"; done',
            'ls "${STATE_DIR}" | sort | tr "\\n" " "; echo',
            after,
        ])
        return run_bash(body)

    def test_only_the_repetition_that_completes_the_case_grades_it(self):
        result = self.run_reps()
        self.assertEqual(result.stdout.count("FINISH_CASE"), 1, result.stdout + result.stderr)
        self.assertIn("FINISH_CASE case-x after rep 3", result.stdout)
        self.assertIn("case-x.rep1.end case-x.rep1.start case-x.rep2.dir", result.stdout)
        # Graded after its own `finished` line, so the log keeps its markers timely.
        self.assertLess(result.stdout.index("finished case-x rep 3"), result.stdout.index("FINISH_CASE"))

    def test_the_opening_turns_timing_lands_beside_each_repetitions_results(self):
        """Run, not read: the bench stub writes the file the unit names in
        KUBE_AGENTS_TIMING_FILE for reps 1 and 3 only, and rep 2's state
        directory holds a stale file from an earlier lease, which must not
        reach rep 2's run directory."""
        runs = 'RUNS="$(mktemp -d)"; : > "${STATE_DIR}/case-x.rep2.timing.json"\n'
        bench = (
            'uv() { mkdir -p "${RUNS}/run_${rep}"; '
            '[ "${rep}" = 2 ] || echo "{\\"turn1_s\\": ${rep}.5}" > "${KUBE_AGENTS_TIMING_FILE}"; '
            'echo "ran 1 task(s); results: ${RUNS}/run_${rep}/results.json"; }\n'
        )
        check = 'for r in 1 2 3; do echo "rep ${r}: $(cat "${RUNS}/run_${r}/timing.json" 2>/dev/null || echo none)"; done'
        result = self.run_reps(runs + bench, check)
        self.assertIn('rep 1: {"turn1_s": 1.5}', result.stdout, result.stdout + result.stderr)
        self.assertIn("rep 2: none", result.stdout)
        self.assertIn('rep 3: {"turn1_s": 3.5}', result.stdout)

    def test_the_replys_shape_lands_beside_each_repetitions_results(self):
        """The same contract for KUBE_AGENTS_SHAPE_FILE: rep 2 delivered no
        reply, so the harness wrote nothing, and its stale file stays out."""
        runs = 'RUNS="$(mktemp -d)"; : > "${STATE_DIR}/case-x.rep2.shape.json"\n'
        bench = (
            'uv() { mkdir -p "${RUNS}/run_${rep}"; '
            '[ "${rep}" = 2 ] || echo "{\\"bot_messages\\": ${rep}}" > "${KUBE_AGENTS_SHAPE_FILE}"; '
            'echo "ran 1 task(s); results: ${RUNS}/run_${rep}/results.json"; }\n'
        )
        check = 'for r in 1 2 3; do echo "rep ${r}: $(cat "${RUNS}/run_${r}/shape.json" 2>/dev/null || echo none)"; done'
        result = self.run_reps(runs + bench, check)
        self.assertIn('rep 1: {"bot_messages": 1}', result.stdout, result.stdout + result.stderr)
        self.assertIn("rep 2: none", result.stdout)
        self.assertIn('rep 3: {"bot_messages": 3}', result.stdout)

    def test_the_eval_run_tag_lands_beside_each_repetitions_results(self):
        """The same contract for KUBE_AGENTS_EVAL_RUN_FILE, which names the run id
        a retried repetition's attempt is told apart by."""
        runs = 'RUNS="$(mktemp -d)"; : > "${STATE_DIR}/case-x.rep2.eval_run.json"\n'
        bench = (
            'uv() { mkdir -p "${RUNS}/run_${rep}"; '
            '[ "${rep}" = 2 ] || echo "{\\"run_id\\": \\"r${rep}\\"}" > "${KUBE_AGENTS_EVAL_RUN_FILE}"; '
            'echo "ran 1 task(s); results: ${RUNS}/run_${rep}/results.json"; }\n'
        )
        check = 'for r in 1 2 3; do echo "rep ${r}: $(cat "${RUNS}/run_${r}/eval_run.json" 2>/dev/null || echo none)"; done'
        result = self.run_reps(runs + bench, check)
        self.assertIn('rep 1: {"run_id": "r1"}', result.stdout, result.stdout + result.stderr)
        self.assertIn("rep 2: none", result.stdout)
        self.assertIn('rep 3: {"run_id": "r3"}', result.stdout)

    def test_the_worker_memory_calls_land_beside_each_repetitions_results(self):
        """The same contract for KUBE_AGENTS_WORKER_MEMORY_FILE, the run's record of
        its workers' session-search and memory calls (#1730)."""
        runs = 'RUNS="$(mktemp -d)"; : > "${STATE_DIR}/case-x.rep2.worker_memory_calls.json"\n'
        bench = (
            'uv() { mkdir -p "${RUNS}/run_${rep}"; '
            '[ "${rep}" = 2 ] || echo "{\\"v\\": ${rep}}" > "${KUBE_AGENTS_WORKER_MEMORY_FILE}"; '
            'echo "ran 1 task(s); results: ${RUNS}/run_${rep}/results.json"; }\n'
        )
        check = 'for r in 1 2 3; do echo "rep ${r}: $(cat "${RUNS}/run_${r}/worker_memory_calls.json" 2>/dev/null || echo none)"; done'
        result = self.run_reps(runs + bench, check)
        self.assertIn('rep 1: {"v": 1}', result.stdout, result.stdout + result.stderr)
        self.assertIn("rep 2: none", result.stdout)
        self.assertIn('rep 3: {"v": 3}', result.stdout)

    def test_the_pull_request_lookups_land_beside_each_repetitions_results(self):
        """The same contract for KUBE_AGENTS_PRIOR_PRS_FILE, the run's record of
        its reads of pull requests (#1730)."""
        runs = 'RUNS="$(mktemp -d)"; : > "${STATE_DIR}/case-x.rep2.prior_prs.json"\n'
        bench = (
            'uv() { mkdir -p "${RUNS}/run_${rep}"; '
            '[ "${rep}" = 2 ] || echo "{\\"v\\": ${rep}}" > "${KUBE_AGENTS_PRIOR_PRS_FILE}"; '
            'echo "ran 1 task(s); results: ${RUNS}/run_${rep}/results.json"; }\n'
        )
        check = 'for r in 1 2 3; do echo "rep ${r}: $(cat "${RUNS}/run_${r}/prior_prs.json" 2>/dev/null || echo none)"; done'
        result = self.run_reps(runs + bench, check)
        self.assertIn('rep 1: {"v": 1}', result.stdout, result.stdout + result.stderr)
        self.assertIn("rep 2: none", result.stdout)
        self.assertIn('rep 3: {"v": 3}', result.stdout)

    def test_the_scratch_reads_land_beside_each_repetitions_results(self):
        """The same contract for KUBE_AGENTS_SCRATCH_READS_FILE, the run's record of
        its reads of the sandbox's scratch directory (#9236)."""
        runs = 'RUNS="$(mktemp -d)"; : > "${STATE_DIR}/case-x.rep2.scratch_reads.json"\n'
        bench = (
            'uv() { mkdir -p "${RUNS}/run_${rep}"; '
            '[ "${rep}" = 2 ] || echo "{\\"v\\": ${rep}}" > "${KUBE_AGENTS_SCRATCH_READS_FILE}"; '
            'echo "ran 1 task(s); results: ${RUNS}/run_${rep}/results.json"; }\n'
        )
        check = 'for r in 1 2 3; do echo "rep ${r}: $(cat "${RUNS}/run_${r}/scratch_reads.json" 2>/dev/null || echo none)"; done'
        result = self.run_reps(runs + bench, check)
        self.assertIn('rep 1: {"v": 1}', result.stdout, result.stdout + result.stderr)
        self.assertIn("rep 2: none", result.stdout)
        self.assertIn('rep 3: {"v": 3}', result.stdout)

    def test_a_repetition_that_gave_up_on_its_lock_leaves_the_case_to_the_loop(self):
        # Rep 2 never gets the task lock: no state file, so the count stops at
        # two and the case is graded after the fan-out with rep 2 MISSING.
        lost = 'lock_acquire() { case "$1" in *lock-task-*) [ "${rep}" != 2 ] && mkdir "$1" 2>/dev/null ;; *) mkdir "$1" 2>/dev/null ;; esac; }'
        result = self.run_reps(lost)
        self.assertNotIn("FINISH_CASE", result.stdout)
        self.assertIn("case-x rep 2 gave up on its task lock", result.stderr)
        self.assertNotIn("case-x.rep2.end", result.stdout)

    def test_a_gateway_that_is_gone_records_every_repetition_as_infrastructure_and_never_launches(self):
        """#3129: when wait_platform_runs reports the gateway Deployment gone,
        the unit records its repetition as infrastructure instead of running
        the bench against a missing install, and latches the state for the
        run, so later units, streams or none, skip the exec and record the
        same way; the last one grades the case."""
        gone = "\n".join(
            [
                lifted_constant("EVAL_INFRA_FAILURE_MARKER"),
                lifted_constant("EVAL_NOT_RUN_DIR"),
                lifted_constant("EVAL_NOT_RUN_STATUS"),
                lifted("record_unit_not_run"),
                'wait_platform_runs() { echo "WAIT ${rep}"; return "${EVAL_GATEWAY_GONE_RC}"; }',
            ]
        )
        result = self.run_reps(gone)
        out = result.stdout + result.stderr
        self.assertEqual(result.stdout.count("WAIT"), 1, out)
        self.assertEqual(result.stderr.count("recorded as infrastructure"), 3, out)
        self.assertNotIn("ran 1 task(s)", result.stdout, "the bench must not launch against a missing install")
        self.assertIn("FINISH_CASE case-x after rep 3", result.stdout, out)
        self.assertIn("install-gone", result.stdout, out)

    def test_a_gone_gateway_leaves_a_state_lock_another_unit_holds(self):
        """The gone-gateway exit comes before this unit takes its state lock,
        so it must not release that lock: another unit sharing it may hold it
        at that moment, and skip_unit's release would take it from under it."""
        gone = "\n".join(
            [
                lifted_constant("EVAL_INFRA_FAILURE_MARKER"),
                lifted_constant("EVAL_NOT_RUN_DIR"),
                lifted_constant("EVAL_NOT_RUN_STATUS"),
                lifted("record_unit_not_run"),
                lifted("release_state_lock"),
                'unit_state_lock() { echo shared-state; }',
                'state_lock_deadline() { echo 1; }',
                'mkdir "${STATE_DIR}/lock-state-shared-state"',
                'wait_platform_runs() { return "${EVAL_GATEWAY_GONE_RC}"; }',
            ]
        )
        after = '[ -d "${STATE_DIR}/lock-state-shared-state" ] && echo "STATE LOCK KEPT" || echo "STATE LOCK RELEASED"'
        result = self.run_reps(gone, after)
        out = result.stdout + result.stderr
        self.assertEqual(result.stderr.count("recorded as infrastructure"), 3, out)
        self.assertIn("STATE LOCK KEPT", result.stdout, out)

    def test_every_repetition_gets_its_own_tunnels(self):
        """The harness owns one port-forward per process and its atexit
        teardown drops a shared listener under every sibling, so each unit
        exports its own local port for the agent API and, from the script's
        named base, for the inject door. Run, not read: the ports the bench
        stub sees are the ones the harness would bind."""
        # The unit sends the bench's stdout to its own log file, so the stub
        # records what it saw in a file of this test's.
        with tempfile.TemporaryDirectory() as tmp:
            record = pathlib.Path(tmp) / "ports"
            ports = (
                f'uv() {{ echo "PORTS rep=${{rep}} api=${{AGENT_LOCAL_PORT}} inject=${{AGENT_INJECT_LOCAL_PORT}} door=${{AGENT_A2A_DOOR_LOCAL_PORT}} console=${{AGENT_CONSOLE_PORT}}" >> "{record}"; '
                'echo "ran 1 task(s); results: /tmp/fake/run_${rep}/results.json"; }'
            )
            result = self.run_reps(ports)
            self.assertEqual(result.returncode, 0, result.stderr)
            recorded = record.read_text(encoding="utf-8") if record.exists() else ""
        seen = re.findall(r"^PORTS rep=(\d) api=(\d+) inject=(\d+) door=(\d+) console=(\d+)$", recorded, re.MULTILINE)
        self.assertEqual([row[0] for row in seen], ["1", "2", "3"], recorded)
        base = int(lifted_constant("EVAL_INJECT_LOCAL_PORT_BASE").split("=")[1])
        for rep, api, inject, door, console in seen:
            self.assertEqual(int(api), 28642 + int(rep))
            self.assertEqual(int(inject), base + int(rep))
            self.assertEqual(int(door), base + 1000 + int(rep))
            # The web console's tunnel (#10581), the same way.
            self.assertEqual(int(console), base + 2000 + int(rep))
        self.assertEqual(len({row[2] for row in seen}), 3)
        self.assertEqual(len({row[3] for row in seen}), 3)
        self.assertEqual(len({row[4] for row in seen}), 3)
        apis, injects, doors, consoles = ({row[i] for row in seen} for i in (1, 2, 3, 4))
        self.assertFalse(apis & injects or apis & doors or injects & doors or consoles & (apis | injects | doors))

    def stamps(self, audit_id: str, gitops_override: str = "") -> list[str]:
        """EVAL_STREAM_STARTED_AT, EVAL_AUDIT_STREAM and EVAL_STREAM_REPO as each of case-y's
        reps, then case-x's, sees them (`-` for unset).
        `date` ticks per call here, so a stamp taken per unit would differ."""
        with tempfile.TemporaryDirectory() as tmp:
            record = pathlib.Path(tmp) / "stamps"
            extra = "\n".join([
                'tick=1000; date() { if [ "$*" = "-u +%s" ]; then tick=$((tick + 1)); echo "${tick}"; '
                'else command date "$@"; fi; }',
                f'ledger_audit_id_for_task() {{ echo "{audit_id}"; }}',
                'reset_audit_ledgers() { :; }',
                'EVAL_LEDGER_REPO=gke-agentic/kube-agents-evals-4-infra',
                f'EVAL_GITOPS_REPO="{gitops_override}"',
                f'uv() {{ echo "STAMP ${{EVAL_CASE_ID}} ${{EVAL_STREAM_STARTED_AT:--}} ${{EVAL_AUDIT_STREAM:--}} ${{EVAL_STREAM_REPO:--}}" >> "{record}"; '
                'echo "ran 1 task(s); results: /tmp/fake/run_${rep}/results.json"; }',
                'for rep in 1 2 3; do run_one_unit ./tasks/y/task.yaml case-y "${rep}" "" "" "$((rep + 3))"; done',
            ])
            result = self.run_reps(extra)
            self.assertEqual(result.returncode, 0, result.stderr)
            recorded = record.read_text(encoding="utf-8") if record.exists() else ""
        return re.findall(r"^STAMP (\S+ \S+ \S+ \S+)$", recorded, re.MULTILINE)

    def test_every_unit_on_a_stream_sees_when_the_stream_began(self):
        """pull_request_opened's accepts_stream_pull_request measures from
        EVAL_STREAM_STARTED_AT: the pull request case-y's rep 1 opened is the
        one case-x's reps find open, so all six must see case-y's rep 1 start."""
        self.assertEqual(
            self.stamps("obtainability-audit"),
            ["case-y 1001 obtainability-audit gke-agentic/kube-agents-evals-4-infra"] * 3
            + ["case-x 1001 obtainability-audit gke-agentic/kube-agents-evals-4-infra"] * 3,
        )

    def test_a_developers_gitops_repo_is_the_streams_repository(self):
        """The deploy told the agent to write to EVAL_GITOPS_REPO, so its pull
        requests are there; `none` is the opt-out, not a repository."""
        self.assertEqual(
            {s.split()[3] for s in self.stamps("obtainability-audit", "me/infra")},
            {"me/infra"},
        )
        self.assertEqual(
            {s.split()[3] for s in self.stamps("obtainability-audit", "none")},
            {"gke-agentic/kube-agents-evals-4-infra"},
        )

    def test_a_case_with_no_stream_gets_no_stream_window(self):
        """Nothing ties a streamless case's earlier pull request to it, so the
        verifier gets no stamp and measures from the run."""
        self.assertEqual(self.stamps(""), ["case-y - - -"] * 3 + ["case-x - - -"] * 3)

    def test_the_state_files_are_written_under_the_task_lock(self):
        unit = lifted("run_one_unit")
        written = unit.index('> "${STATE_DIR}/${name}.rep${rep}.end"')
        counted = unit.index('finished_reps="$(finished_rep_count "${name}")"')
        # The last release: the early ones are the give-up paths.
        released = unit.rindex('lock_release "${STATE_DIR}/lock-task-${name}"')
        self.assertLess(written, counted)
        self.assertLess(counted, released)
        # The last finish_case: the main path's (the gone-gateway exit grades
        # earlier, under the same rule).
        self.assertLess(released, unit.rindex('finish_case "${task}" "${name}"'))
        # A repetition the launcher could not start writes its record and is
        # counted the same way, under the lock, before it lets go.
        skip = lifted("skip_unit")
        self.assertLess(skip.index('record_unit_not_run "${name}"'), skip.index("finished_rep_count"))
        self.assertLess(skip.index("finished_rep_count"), skip.index('lock_release "${STATE_DIR}/lock-task-${name}"'))
        self.assertLess(skip.index('lock_release "${STATE_DIR}/lock-task-${name}"'), skip.index('finish_case "${task}" "${name}"'))

    FINISH_STUBS = """
lock_acquire() { echo "lock $(basename "$1")"; }
lock_release() { echo "unlock $(basename "$1")"; }
grade_case() { echo "Task $2 Result: [PASSED] passed all 3 repetitions"; echo "  rep 1: pass -- ok"; echo "WARNING: $2: a bench-gate note" >&2; : > "${ARTIFACT_DIR}/case-$2.json"; return "${GRADE_STATUS:-0}"; }
record_case() { echo "  recorded $1: 3/3 -> store"; }
STATE_DIR="$(mktemp -d)"; ARTIFACT_DIR="$(mktemp -d)"
EVAL_GRADING_LOG_FILE="eval-grading.log"; EVAL_GRADING_LOG="${ARTIFACT_DIR}/${EVAL_GRADING_LOG_FILE}"
"""

    def run_finish(self, grade_status: int) -> subprocess.CompletedProcess:
        body = "\n".join([
            lifted("finish_case"),
            self.FINISH_STUBS,
            f"GRADE_STATUS={grade_status}",
            "finish_case ./tasks/x/task.yaml case-x",
            '[ -f "${STATE_DIR}/case-x.graded" ] && echo GRADED || echo NOT_GRADED',
            'echo "GRADING_LOG=${EVAL_GRADING_LOG}"',
        ])
        return run_bash(body)

    @staticmethod
    def grading_log(out: str) -> str:
        """What finish_case appended to the grading artifact, "" when nothing."""
        path = re.search(r"^GRADING_LOG=(.*)$", out, re.MULTILINE).group(1)
        return pathlib.Path(path).read_text() if os.path.exists(path) else ""

    def test_a_graded_case_is_marked_recorded_and_its_block_goes_to_the_artifact(self):
        out = self.run_finish(0).stdout
        self.assertIn("GRADED", out)
        block = self.grading_log(out)
        self.assertLess(block.index("Task case-x Result:"), block.index("  recorded case-x"))
        # The job log gets the pointer, between the lock lines, and none of the detail.
        pointer = "case-x: graded; its block is in eval-grading.log"
        self.assertLess(out.index("lock lock-grade"), out.index(pointer))
        self.assertLess(out.index(pointer), out.index("unlock lock-grade"))
        self.assertNotIn("Task case-x Result:", out, "grading detail never reaches the public job log")
        self.assertNotIn("recorded case-x", out)
        # bench-gate's stderr is not grading detail: it stays on the job log.
        self.assertIn("WARNING: case-x: a bench-gate note", self.run_finish(0).stderr)
        self.assertNotIn("a bench-gate note", block)

    def test_a_grading_that_failed_is_left_for_the_loop_after_the_fan_out(self):
        out = self.run_finish(2).stdout
        self.assertIn("NOT_GRADED", out)
        self.assertIn("grading case-x inside the fan-out failed (status 2)", out)
        self.assertNotIn("recorded case-x", out)
        self.assertNotIn("Task case-x Result:", out)
        self.assertIn("Task case-x Result:", self.grading_log(out), "what the grading printed before failing is kept")
        self.assertIn("unlock lock-grade", out, "the throttle is released either way")

    def test_the_loop_after_the_fan_out_skips_what_the_fan_out_graded(self):
        src = SCRIPT.read_text(encoding="utf-8")
        loop = src[src.index("# ─── Per-case verdicts, in the order TASKS declares"):src.index('profile_begin "record + final gate"')]
        self.assertIn('if [ -f "${STATE_DIR}/${TASK_NAME}.graded" ] && [ -f "${CASE_JSON}" ]; then', loop)
        self.assertIn('grade_case "${TASK}" "${TASK_NAME}" >> "${EVAL_GRADING_LOG}" || {', loop)
        self.assertNotIn('"${EVAL_GRADING_LOG}" 2>&1', loop, "stderr stays on the job log")
        self.assertIn('CASE_RESULTS+=(--case-result "${CASE_JSON}")', loop)

    def test_grading_detail_reaches_the_job_log_nowhere(self):
        """Every writer of grading detail -- `bench-gate case` through
        grade_case, `bench-gate suite`'s table -- lands in EVAL_GRADING_LOG,
        and the ledger lines that quote audit titles and token lifetimes go
        the same way. The live job log of a public repository is served to
        anyone by Deck; who reads the artifact is the bucket's IAM."""
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('cat "${block}" >> "${EVAL_GRADING_LOG}"', lifted("finish_case"))
        self.assertIn('--json-out "${ARTIFACT_DIR}/eval-verdict.json") >> "${EVAL_GRADING_LOG}" || SUITE_STATUS=$?', src)
        self.assertIn('sed "s/^/Ledger reset (${label}): /" >> "${EVAL_GRADING_LOG}"', lifted("reset_audit_ledgers"))
        self.assertIn('expires ${expires}${budget:+; ${budget}}" >> "${EVAL_GRADING_LOG}"', lifted("mint_ledger_token"))
        self.assertEqual(src.count("uv run bench-gate case"), 1, "grade_case is the one caller; both of its call sites redirect")
        # The table pointer is printed only when the table exists; a suite
        # that died before writing it says so instead.
        self.assertIn('if [ -f "${ARTIFACT_DIR}/${EVAL_VERDICT_MARKDOWN_FILE}" ]; then', src)
        self.assertIn('WARNING: bench-gate suite exited ${SUITE_STATUS} without writing', src)
        # The two sides of the artifact's name: the script writes it, the
        # collector reads it; a rename on one side records every build with
        # no tasks, and nothing else pins the pair.
        from eval_dashboard import collect
        name = re.search(r'^readonly EVAL_GRADING_LOG_FILE="([^"]+)"$', src, re.MULTILINE).group(1)
        self.assertEqual(name, os.path.basename(collect.EVAL_GRADING_FILE))
        # A grading the loop after the fan-out could not run still stops the
        # job, and the job log says where its output went.
        loop = src[src.index("# ─── Per-case verdicts, in the order TASKS declares"):src.index('profile_begin "record + final gate"')]
        self.assertIn('echo "ERROR: grading ${TASK_NAME} failed (status ${rc}); its output is in ${EVAL_GRADING_LOG_FILE}" >&2', loop)
        self.assertIn('exit "${rc}"', loop)

    def test_both_record_calls_share_the_manifest(self):
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('--recorded-manifest "${EVAL_RECORDED_MANIFEST}"', lifted("record_case"))
        tail = src[src.index('echo ">>> [$(date -u +\'%Y-%m-%dT%H:%M:%SZ\')] Recording baseline evidence from main <<<"'):]
        self.assertIn('--recorded-manifest "${EVAL_RECORDED_MANIFEST}"', tail)
        # The decision the in-lane record reads is taken before the fan-out.
        self.assertLess(src.index('EVAL_IS_MAIN_RUN="true"'), src.index("run_one_unit() {"))
        self.assertLess(src.index("EVAL_RECORDED_MANIFEST="), src.index("run_one_unit() {"))

    def test_the_run_marks_its_suite_step_reached_before_writing_its_own_verdict(self):
        """The one line that keeps the EXIT trap's cut-off table from
        overwriting a finished run's verdict is `EVAL_SUITE_REACHED=1`, set
        in the main body after the fan-out's `wait` and before the run's own
        `bench-gate suite`; report_partial_verdict returns on it. Dropped,
        moved below the suite call, or moved into the `(cd ...)` subshell,
        every run that reached its verdict would have the trap rewrite
        eval-verdict.md / .json with the PARTIAL banner, and the suite would
        stay green. test_ci_eval_trap.py proves the function honours the
        variable; this pins that the script sets it, where it must.
        """
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(src.count("\nwait\n"), 1, "one fan-out wait in the main body")
        self.assertEqual(src.count("\nEVAL_SUITE_REACHED=1\n"), 1, "set once, at top level")
        own_suite = '(cd "${BENCH_DIR}" && uv run bench-gate suite \\\n  "${CASE_RESULTS[@]}"'
        self.assertLess(src.index("\nwait\n"), src.index("\nEVAL_SUITE_REACHED=1\n"))
        self.assertLess(src.index("\nEVAL_SUITE_REACHED=1\n"), src.index(own_suite))
        self.assertIn('[ -z "${EVAL_SUITE_REACHED:-}" ] || return 0', lifted("report_partial_verdict"))


class RunDirRecoveryTest(unittest.TestCase):
    def test_the_results_line_regex_recovers_the_run_directory(self):
        src = SCRIPT.read_text(encoding="utf-8")
        match = re.search(r'dir="\$\(grep[^\n]*\)"', src)
        if match is None:  # pragma: no cover
            raise AssertionError(f"run-directory recovery pipeline not found in {SCRIPT}")
        body = "\n".join(
            [
                'log="$(mktemp)"',
                # The [TS ...] prefix and the absolute path are what the real
                # log carries; a crashed run carries neither.
                "cat > \"$log\" <<'EOF'",
                "[TS 1788137774.137] some other line",
                "[TS 1788137775.001] ran 1 task(s), 0 failed; results: /abs/bench/results/run_20260831_010203_000001/results.json",
                "EOF",
                match.group(0),
                'echo "DIR=${dir}"',
                ': > "$log"',
                match.group(0),
                'echo "EMPTY=[${dir}]"',
            ]
        )
        result = run_bash(body)
        self.assertIn("DIR=/abs/bench/results/run_20260831_010203_000001", result.stdout)
        self.assertIn("EMPTY=[]", result.stdout)


TASKS_DIR = REPO_ROOT / "bench" / "tasks"
TF_ROOT = REPO_ROOT / "bench" / "tf"
# The onboarding markers a stack under the onboarding state lock rewrites. The
# stacks that touch the Planning Agent's `oobe` job all write one of them too.
ONBOARDING_STATE = re.compile(r"bootstrap_scan_filed|bootstrap_handoff_filed|oobe_audits_fired")
# The stack-bearing cases the script runs off the infra lock (infra_lock_exempt).
EXEMPT_CASES = (
    "oobe-first-run-audits",
    "autoops-warning-event-no-action-triage",
    "fleet-audit-scheduled-run-files-the-finding",
    "fleet-audit-scheduled-drift-run-files-the-finding",
    "fleet-audit-scheduled-obtainability-run-files-the-finding",
    "fleet-audit-scheduled-stockout-prevention-run-files-the-finding",
    "fleet-audit-scheduled-networking-run-files-the-finding",
    "fleet-audit-scheduled-patch-run-files-the-finding",
    "fleet-audit-scheduled-cost-run-files-the-finding",
    "fleet-audit-scheduled-gce-compute-run-files-the-finding",
    "fleet-audit-scheduled-ai-security-run-files-the-finding",
    "fleet-audit-canary-shadow-run-stores-only",
    "fleet-audit-canary-seal-settles-a-scrubbed-record",
    "upgrade-retrospective-canary-merges-child-reviews",
    "fleet-drift-canary-votes-over-child-records",
    "onboarding-canary-merges-sealed-child-records",
)
# The two waits of an exempt stack's apply, by name. audit-chat-report waits
# for a run already going and then for the one it fired, and takes both as
# variables, which the case may set.
EXEMPT_STACK_WAITS = ("own_wait", "chain_wait")
# The audit job each scheduled-run case on audit-chat-report fires, past the
# compliance case's default.
SCHEDULED_RUN_JOBS = {
    "fleet-audit-scheduled-drift-run-files-the-finding": "fleet-consistency-drift",
    "fleet-audit-scheduled-obtainability-run-files-the-finding": "obtainability-audit",
    "fleet-audit-scheduled-stockout-prevention-run-files-the-finding": "stockout-prevention",
    "fleet-audit-scheduled-networking-run-files-the-finding": "gcp-networking-fabric-audit",
    "fleet-audit-scheduled-patch-run-files-the-finding": "security-patch-orchestrator",
    "fleet-audit-scheduled-cost-run-files-the-finding": "fleet-wide-cost-analysis",
    "fleet-audit-scheduled-gce-compute-run-files-the-finding": "gce-compute-fleet-audit",
    "fleet-audit-scheduled-ai-security-run-files-the-finding": "ai-security-audit",
}
# The stack whose cases share one state file, and the state lock they hold.
AUDIT_CHAT_REPORT_STACK = "prebuilt/audit-chat-report"
AUDIT_CHAT_REPORT_LOCK = "audit-chat-report"
EXEMPT_STACK_WAITS_BY_CASE = {
    "fleet-audit-scheduled-run-files-the-finding": ("own_wait", "run_wait"),
    "fleet-audit-scheduled-drift-run-files-the-finding": ("own_wait", "run_wait"),
    "fleet-audit-scheduled-obtainability-run-files-the-finding": ("own_wait", "run_wait"),
    "fleet-audit-scheduled-stockout-prevention-run-files-the-finding": ("own_wait", "run_wait"),
    "fleet-audit-scheduled-networking-run-files-the-finding": ("own_wait", "run_wait"),
    "fleet-audit-scheduled-patch-run-files-the-finding": ("own_wait", "run_wait"),
    "fleet-audit-scheduled-cost-run-files-the-finding": ("own_wait", "run_wait"),
    "fleet-audit-scheduled-gce-compute-run-files-the-finding": ("own_wait", "run_wait"),
    "fleet-audit-scheduled-ai-security-run-files-the-finding": ("own_wait", "run_wait"),
    # The fleet-audit lane's canary (#7832): its stack
    # (prebuilt/builtin-schedule-run-now) waits for the schedule to be idle,
    # out the fired run, and for its delivery, all in its apply.
    "fleet-audit-canary-shadow-run-stores-only": ("idle_wait", "run_wait", "delivery_wait"),
    # The upgrade retrospective canary's case (#8996), on the same stack.
    "upgrade-retrospective-canary-merges-child-reviews": ("idle_wait", "run_wait", "delivery_wait"),
    # The drift canary's case (#8845), on the same stack.
    "fleet-drift-canary-votes-over-child-records": ("idle_wait", "run_wait", "delivery_wait"),
    # The onboarding canary's case (#5623), on the same stack.
    "onboarding-canary-merges-sealed-child-records": ("idle_wait", "run_wait", "delivery_wait"),
    # The record seal's case over a record the answer scrub changes (#9847), on the same stack.
    "fleet-audit-canary-seal-settles-a-scrubbed-record": ("idle_wait", "run_wait", "delivery_wait"),
}
# The fleet-audit lane's canary stack, whose cases share one state file too.
BUILTIN_SCHEDULE_RUN_NOW_STACK = "prebuilt/builtin-schedule-run-now"
BUILTIN_SCHEDULE_RUN_NOW_LOCK = "builtin-schedule-run-now"


def task_stack(case: str) -> str:
    """The stack the script resolves for a case, through its own task_stack."""
    out = run_bash(lifted("task_stack") + f' && task_stack "{TASKS_DIR / case / "task.yaml"}"').stdout
    return out.strip()


def stack_text(stack: str) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted((TF_ROOT / stack).rglob("*")) if p.is_file() and p.suffix in {".tf", ".py", ".sh"})


def shell_answer(function: str, call: str) -> subprocess.CompletedProcess:
    return run_bash(lifted(function) + "\n" + call)


class StateLockTest(unittest.TestCase):
    """A stack-bearing case can run off the infra lock (infra_lock_exempt).

    The infra lock kept every stack apart, the onboarding cases included, so
    an exempt case needs two things in its place: a private kubeconfig, since
    devops-bench runs get-credentials for the stack's output on the shared one,
    and a state lock with the cases whose stacks rewrite the same install state.
    One state is kept apart across stacks by the nightly's parts and by no
    lock: the Platform Agent's cron roster (scripts/test_ci_eval_nightly.py
    holds the parts).
    """

    def exempt(self, case: str) -> bool:
        return shell_answer("infra_lock_exempt", f"infra_lock_exempt {case}").returncode == 0

    def state_lock(self, case: str) -> str:
        return shell_answer("unit_state_lock", f"unit_state_lock {case}").stdout.strip()

    def test_only_the_listed_cases_are_exempt(self):
        for case in EXEMPT_CASES:
            with self.subTest(case=case):
                self.assertTrue(self.exempt(case))
        for case in ("bootstrap-discovery-fanout", "gpu-stress-test-diagnosis", "capacity-pinned-pool-probe",
                     "autoops-warning-event-triage"):
            with self.subTest(case=case):
                self.assertFalse(self.exempt(case))

    def test_an_exempt_case_is_no_infra_contender(self):
        src = SCRIPT.read_text(encoding="utf-8")
        self.assertIn('if [ -n "${TASK_STACK}" ] && ! infra_lock_exempt "${TASK_NAME}"; then', src)
        # Defined before the loop that calls it, which runs at top level.
        self.assertLess(src.index("infra_lock_exempt() {"), src.index('! infra_lock_exempt "${TASK_NAME}"'))
        self.assertLess(src.index("unit_state_lock() {"), src.index('! infra_lock_exempt "${TASK_NAME}"'))

    def test_every_stack_that_rewrites_onboarding_state_holds_the_onboarding_lock(self):
        # Against the real files: a new stack that touches the markers without
        # the lock would race oobe-first-run-audits, which the infra lock no
        # longer keeps apart from it.
        rewriters = []
        for task in sorted(TASKS_DIR.glob("*/task.yaml")):
            case = task.parent.name
            stack = task_stack(case)
            if not stack:
                continue
            # A stack the script resolves but this test cannot read would pass
            # unchecked, so it is a failure, not a skip.
            self.assertTrue((TF_ROOT / stack).is_dir(), f"{case}: stack {stack!r} is not a directory under bench/tf")
            if ONBOARDING_STATE.search(stack_text(stack)):
                rewriters.append(case)
        self.assertIn("oobe-first-run-audits", rewriters)
        self.assertIn("bootstrap-discovery-fanout", rewriters)
        for case in rewriters:
            with self.subTest(case=case):
                self.assertEqual(self.state_lock(case), "onboarding")
        self.assertEqual(self.state_lock("capacity-pinned-pool-probe"), "")

    def test_every_case_on_the_audit_chat_report_stack_holds_its_lock(self):
        # Against the real files: each apply of the stack clears its one state
        # file first and the grade reads that file for its clock, so two of its
        # cases on one install at once would reset each other's clock.
        cases = [t.parent.name for t in sorted(TASKS_DIR.glob("*/task.yaml")) if task_stack(t.parent.name) == AUDIT_CHAT_REPORT_STACK]
        self.assertIn("fleet-audit-scheduled-run-files-the-finding", cases)
        self.assertIn("fleet-audit-scheduled-drift-run-files-the-finding", cases)
        for case in cases:
            with self.subTest(case=case):
                self.assertEqual(self.state_lock(case), AUDIT_CHAT_REPORT_LOCK)
        self.assertNotEqual(self.state_lock("fleet-audit-unchanged-manifest-skips-synthesis"), AUDIT_CHAT_REPORT_LOCK)

    def test_every_case_on_the_builtin_schedule_run_now_stack_holds_its_lock(self):
        # The same against the canary stack: each apply removes its one state
        # file first and the grade reads the fire time in it, and the
        # fleet-audit lane runs all of the stack's cases on one install. A
        # stack that calls it as a module writes the same file.
        def on_stack(case: str) -> bool:
            stack = task_stack(case)
            if not stack:
                return False
            return stack == BUILTIN_SCHEDULE_RUN_NOW_STACK or re.search(r'^\s*source\s*=\s*"\.\./builtin-schedule-run-now"', stack_text(stack), re.M) is not None

        cases = [t.parent.name for t in sorted(TASKS_DIR.glob("*/task.yaml")) if on_stack(t.parent.name)]
        self.assertIn("fleet-audit-canary-shadow-run-stores-only", cases)
        self.assertIn("upgrade-retrospective-canary-merges-child-reviews", cases)
        self.assertIn("fleet-drift-canary-votes-over-child-records", cases)
        self.assertIn("onboarding-canary-merges-sealed-child-records", cases)
        self.assertIn("ai-security-canary-shadow-run-stores-only", cases)
        self.assertIn("fleet-audit-canary-seal-settles-a-scrubbed-record", cases)
        for case in cases:
            with self.subTest(case=case):
                self.assertEqual(self.state_lock(case), BUILTIN_SCHEDULE_RUN_NOW_LOCK)

    def test_an_exempt_stack_reaches_its_cluster_through_its_own_kubeconfig(self):
        for case in EXEMPT_CASES:
            with self.subTest(case=case):
                self.assertTrue(self.exempt(case))
                main = (TF_ROOT / task_stack(case) / "main.tf").read_text(encoding="utf-8")
                # Code only: a stack's header comment may name kubectl before
                # any command runs (builtin-schedule-run-now's does).
                code = re.sub(r"(?m)^\s*#.*$", "", main)
                own = re.search(r'KUBECONFIG="\$\w+/config"', code).start()
                self.assertLess(own, code.index("get-credentials"))
                # builtin-schedule-run-now runs its kubectl through run_now.py,
                # under the same exported KUBECONFIG, so it may name none here.
                if "kubectl" in code:
                    self.assertLess(own, code.index("kubectl"))

    def test_the_state_lock_is_taken_after_the_stream_waits_or_with_the_infra_lock(self):
        # Off the infra lock, a unit takes it once its stream locks are held and
        # wait_platform_runs is over, so it holds the state only while its stack
        # is in use. A stack-bearing unit takes it only while it holds the infra
        # lock, so it never holds the state lock while queued for infra.
        unit = lifted("run_one_unit")
        task_lock = unit.index('lock_acquire "${STATE_DIR}/lock-task-${name}"')
        stream_lock = unit.index('lock_acquire "${STATE_DIR}/lock-stream-${s}"')
        wait = unit.index('wait_platform_runs "${name} rep ${rep}" "${streams}"')
        blocking = unit.index('lock_acquire "${STATE_DIR}/lock-state-${state_lock}"')
        infra_lock = unit.index('lock_acquire "${STATE_DIR}/lock-infra"')
        one_try = unit.index('mkdir "${STATE_DIR}/lock-state-${state_lock}"')
        self.assertIn('if [ -n "${state_lock}" ] && [ -z "${has_stack}" ]', unit[wait:blocking])
        self.assertLess(task_lock, stream_lock)
        self.assertLess(stream_lock, wait)
        self.assertLess(wait, blocking)
        self.assertLess(blocking, infra_lock)
        self.assertLess(infra_lock, one_try)
        # Given back after the run and in skip_unit, the two places a unit
        # reaches only holding it; no give-up path before them took it.
        self.assertEqual(unit.count('release_state_lock "${name}"'), 1)
        self.assertIn('release_state_lock "${name}"', lifted("skip_unit"))

    def stack_unit(self, hold_state: str, deadline: int) -> subprocess.CompletedProcess:
        body = "\n".join(
            [
                lifted_constant("EVAL_INJECT_LOCAL_PORT_BASE"),
                lifted_constant("EVAL_GATEWAY_GONE_RC"),
                lifted_constant("EVAL_INSTALL_GONE_MARKER"),
                lifted_constant("EVAL_TIMING_FILE"),
                lifted_constant("EVAL_SHAPE_FILE"),
                lifted_constant("EVAL_RUN_TAG_FILE"),
                lifted_constant("EVAL_WORKER_MEMORY_FILE"),
                lifted_constant("EVAL_PRIOR_PRS_FILE"),
                lifted_constant("EVAL_SCRATCH_READS_FILE"),
                lifted("unit_task_path"),
                lifted("finished_rep_count"),
                lifted("case_repetitions"),
                lifted("skip_unit"),
                lifted("run_one_unit"),
                PerCaseGradingTest.UNIT_STUBS,
                lifted("release_state_lock"),
                'ACQ_LOG="$(mktemp)"',
                'lock_acquire() { echo "$(basename "$1")" >> "${ACQ_LOG}"; mkdir "$1" 2>/dev/null; }',
                "unit_state_lock() { echo onboarding; }",
                "state_lock_deadline() { echo 0; }",
                f"INFRA_LOCK_DEADLINE={deadline}; STATE_LOCK_RETRY_SECONDS=1",
                'mkdir "${STATE_DIR}/lock-state-onboarding"',
                f'( sleep {hold_state}; rmdir "${{STATE_DIR}}/lock-state-onboarding" ) &' if hold_state else ":",
                'uv() { [ -d "${STATE_DIR}/lock-state-onboarding" ] && [ -d "${STATE_DIR}/lock-infra" ] && echo "BOTH"; echo "ran 1 task(s); results: /tmp/fake/run_1/results.json"; }',
                'run_one_unit ./tasks/x/task.yaml case-x 1 "" true 1 2>&1 | tail -1',
                'cat "${EVAL_LOG_DIR}/eval_case-x_rep1.log" 2>/dev/null',
                'echo "INFRA_TRIES=$(grep -c lock-infra "${ACQ_LOG}")"',
                'ls "${STATE_DIR}" | grep "^lock-" | tr "\\n" " "; echo',
            ]
        )
        return run_bash(body)

    def test_a_busy_state_lock_sends_the_infra_lock_back_to_the_queue(self):
        out = self.stack_unit(hold_state="2.5", deadline=60).stdout
        self.assertIn("BOTH", out)
        self.assertGreaterEqual(int(re.search(r"INFRA_TRIES=(\d+)", out).group(1)), 2)
        self.assertNotIn("lock-", out.splitlines()[-1])

    def test_a_state_lock_that_never_frees_is_a_loud_give_up_that_takes_nothing(self):
        out = self.stack_unit(hold_state="", deadline=3).stdout
        self.assertIn("gave up on the infra lock with the onboarding state lock", out)
        self.assertNotIn("BOTH", out)
        # The other holder's state lock stays; this unit left neither infra
        # nor its task lock behind.
        self.assertEqual(out.splitlines()[-1].split(), ["lock-state-onboarding"])

    def test_the_lock_is_held_and_given_back_by_a_real_unit(self):
        body = "\n".join(
            [
                lifted_constant("EVAL_INJECT_LOCAL_PORT_BASE"),
                lifted_constant("EVAL_GATEWAY_GONE_RC"),
                lifted_constant("EVAL_INSTALL_GONE_MARKER"),
                lifted_constant("EVAL_TIMING_FILE"),
                lifted_constant("EVAL_SHAPE_FILE"),
                lifted_constant("EVAL_RUN_TAG_FILE"),
                lifted_constant("EVAL_WORKER_MEMORY_FILE"),
                lifted_constant("EVAL_PRIOR_PRS_FILE"),
                lifted_constant("EVAL_SCRATCH_READS_FILE"),
                lifted("unit_task_path"),
                lifted("finished_rep_count"),
                lifted("case_repetitions"),
                lifted("skip_unit"),
                lifted("run_one_unit"),
                PerCaseGradingTest.UNIT_STUBS,
                lifted("release_state_lock"),
                'unit_state_lock() { echo onboarding; }',
                'state_lock_deadline() { echo 1; }',
                'uv() { [ -d "${STATE_DIR}/lock-state-onboarding" ] && echo "HELD"; echo "ran 1 task(s); results: /tmp/fake/run_1/results.json"; }',
                'run_one_unit ./tasks/x/task.yaml case-x 1 "" "" 1 >/dev/null 2>&1',
                'cat "${EVAL_LOG_DIR}/eval_case-x_rep1.log"',
                '[ -d "${STATE_DIR}/lock-state-onboarding" ] && echo "LEFT" || echo "RELEASED"',
            ]
        )
        out = run_bash(body).stdout
        self.assertIn("HELD", out)
        self.assertIn("RELEASED", out)

    @staticmethod
    def stack_variable(case: str, name: str) -> str | None:
        """What a case's stack gets for one of its variables, as text: the value
        the case sets under infrastructure.variables, else the default in the
        stack's variables.tf. None when neither has it, or when the default is
        in a form this does not read (a string with a quote inside it)."""
        task = yaml.safe_load((TASKS_DIR / case / "task.yaml").read_text(encoding="utf-8"))
        set_by_case = (task.get("infrastructure") or {}).get("variables") or {}
        if name in set_by_case:
            return str(set_by_case[name])
        variables = TF_ROOT / task_stack(case) / "variables.tf"
        if not variables.is_file():
            return None
        # The block runs to the first line that is a closing brace alone, so a
        # brace inside a description does not end it.
        block = re.search(rf'^variable "{name}" \{{\n(.*?)^\}}$', variables.read_text(encoding="utf-8"), re.M | re.S)
        default = re.search(r'^\s*default\s*=\s*"?([^"\n#]*?)"?\s*(?:#.*)?$', block.group(1), re.M) if block else None
        return default.group(1) if default else None

    def test_the_hold_covers_the_exempt_stacks_waits(self):
        # STATE_LOCK_HOLD_SECONDS stands for the time an exempt stack's apply
        # can wait: its own_wait plus its chain_wait, as locals in its main.tf.
        # A stack that takes its waits as variables is read through the case
        # (EXEMPT_STACK_WAITS_BY_CASE). The turn and teardown on top fit in the
        # INFRA_LOCK_DEADLINE term state_lock_deadline adds. The script reads
        # the bound for a state-lock holder only; a case with no state lock is
        # held to it all the same, so that every exempt stack's waits are
        # written down and under one figure.
        hold = int(lifted_constant("STATE_LOCK_HOLD_SECONDS").split("=")[1])
        exempt = [t.parent.name for t in sorted(TASKS_DIR.glob("*/task.yaml")) if self.exempt(t.parent.name)]
        self.assertIn("oobe-first-run-audits", exempt)
        for case in exempt:
            with self.subTest(case=case):
                waits = []
                if case in EXEMPT_STACK_WAITS_BY_CASE:
                    for name in EXEMPT_STACK_WAITS_BY_CASE[case]:
                        wait = self.stack_variable(case, name)
                        self.assertIsNotNone(wait, f"{case}: no {name} in its task file or its stack's variables.tf")
                        waits.append(int(wait))
                else:
                    main = (TF_ROOT / task_stack(case) / "main.tf").read_text(encoding="utf-8")
                    for name in EXEMPT_STACK_WAITS:
                        match = re.search(rf"^\s*{name}\s*=\s*(\d+)\s*$", main, re.M)
                        self.assertIsNotNone(match, f"{case}: no {name} local in its stack's main.tf")
                        waits.append(int(match.group(1)))
                self.assertLessEqual(sum(waits), hold)

    def test_a_stack_variable_is_read_from_the_case_before_the_stacks_default(self):
        # The case sets run_wait under the stack's default, and leaves own_wait
        # and audit_job to the defaults.
        case = "fleet-audit-scheduled-run-files-the-finding"
        self.assertEqual(self.stack_variable(case, "run_wait"), "3000")
        self.assertEqual(self.stack_variable(case, "own_wait"), "3600")
        self.assertEqual(self.stack_variable(case, "audit_job"), "compliance-audit")
        self.assertIsNone(self.stack_variable(case, "no_such_variable"))
        # The other cases set the job they fire, which the stream test reads.
        for case, job in SCHEDULED_RUN_JOBS.items():
            with self.subTest(case=case):
                self.assertEqual(self.stack_variable(case, "audit_job"), job)

    def test_an_exempt_stack_that_fires_an_audit_job_holds_that_audits_stream(self):
        # Off the infra lock, the stream lock is what keeps a stack that sets
        # an audit's stored report aside and fires its job apart from the other
        # cases on that audit. The runner takes it for the streams a case
        # declares, so the case must declare the job its stack fires.
        exempt = [t.parent.name for t in sorted(TASKS_DIR.glob("*/task.yaml")) if self.exempt(t.parent.name)]
        firing = [case for case in exempt if "trigger_job" in stack_text(task_stack(case))]
        self.assertIn("fleet-audit-scheduled-run-files-the-finding", firing)
        for case in firing:
            with self.subTest(case=case):
                # The job the stack fires is its audit_job variable; a stack
                # that fires anything else needs this test taught to read it.
                main = (TF_ROOT / task_stack(case) / "main.tf").read_text(encoding="utf-8")
                self.assertRegex(main, r'arm fire [^\n]*"\$\{var\.audit_job\}"')
                task = yaml.safe_load((TASKS_DIR / case / "task.yaml").read_text(encoding="utf-8"))
                self.assertIn(self.stack_variable(case, "audit_job"), task.get("audit_streams") or [])

    def give_up_on_busy_state_lock(self, has_stack: str) -> str:
        body = "\n".join(
            [
                lifted_constant("EVAL_INJECT_LOCAL_PORT_BASE"),
                lifted_constant("EVAL_GATEWAY_GONE_RC"),
                lifted_constant("EVAL_INSTALL_GONE_MARKER"),
                lifted_constant("EVAL_TIMING_FILE"),
                lifted_constant("EVAL_SHAPE_FILE"),
                lifted_constant("EVAL_RUN_TAG_FILE"),
                lifted_constant("EVAL_WORKER_MEMORY_FILE"),
                lifted_constant("EVAL_PRIOR_PRS_FILE"),
                lifted_constant("EVAL_SCRATCH_READS_FILE"),
                lifted("unit_task_path"),
                lifted("finished_rep_count"),
                lifted("case_repetitions"),
                lifted("skip_unit"),
                lifted("run_one_unit"),
                PerCaseGradingTest.UNIT_STUBS,
                lifted("release_state_lock"),
                lifted("release_streams"),
                'ACQ_LOG="$(mktemp)"',
                'lock_acquire() { mkdir "$1" 2>/dev/null && echo "$(basename "$1")" >> "${ACQ_LOG}"; }',
                "unit_state_lock() { echo onboarding; }",
                "state_lock_deadline() { echo 0; }",
                "INFRA_LOCK_DEADLINE=3; STATE_LOCK_RETRY_SECONDS=1",
                'mkdir "${STATE_DIR}/lock-state-onboarding"',
                f'run_one_unit ./tasks/x/task.yaml case-x 1 "" "{has_stack}" 1 "s-one s-two" 2>&1 | tail -1',
                'echo "HELD=$(grep -c "^lock-stream-" "${ACQ_LOG}")"',
                'ls "${STATE_DIR}" | grep "^lock-" | tr "\\n" " "; echo',
            ]
        )
        return run_bash(body).stdout

    def test_a_unit_that_gives_up_on_the_state_lock_keeps_no_stream(self):
        # Both give-up paths hand back the streams the unit already holds;
        # without that, every later unit on them waits out its own deadline.
        for has_stack, said in (("true", "gave up on the infra lock with the onboarding state lock"), ("", "gave up on the onboarding state lock")):
            with self.subTest(has_stack=has_stack):
                out = self.give_up_on_busy_state_lock(has_stack)
                self.assertIn(said, out)
                self.assertIn("HELD=2", out)
                self.assertEqual(out.splitlines()[-1].split(), ["lock-state-onboarding"])

    def test_the_state_lock_deadline_outlasts_every_holder(self):
        # Each case on the lock keeps its stack applied while it holds it, and a
        # stack-bearing waiter queues for infra between its tries.
        body = "\n".join(
            [
                lifted("unit_state_lock"),
                lifted("state_lock_deadline"),
                lifted_constant("STATE_LOCK_HOLD_SECONDS"),
                "INFRA_LOCK_DEADLINE=100",
                "TASK_NAMES=(oobe-first-run-audits bootstrap-discovery-fanout capacity-pinned-pool-probe bootstrap-inventory-ranking-delivery)",
                "state_lock_deadline onboarding",
                "state_lock_deadline none",
            ]
        )
        hold = int(lifted_constant("STATE_LOCK_HOLD_SECONDS").split("=")[1])
        self.assertEqual(run_bash(body).stdout.split(), [str(3 * (100 + hold)), "0"])

    def test_the_task_lock_waits_out_a_previous_rep_on_the_state_lock(self):
        unit = lifted("run_one_unit")
        term = unit.index('if [ -n "${state_lock}" ]; then')
        self.assertIn('lock_deadline=$(( lock_deadline + $(state_lock_deadline "${state_lock}") ))', unit[term:])
        self.assertLess(term, unit.index('lock_acquire "${STATE_DIR}/lock-task-${name}"'))

    def test_only_an_exempt_unit_runs_on_a_private_kubeconfig(self):
        body_for = lambda exempt: "\n".join(  # noqa: E731
            [
                lifted_constant("EVAL_INJECT_LOCAL_PORT_BASE"),
                lifted_constant("EVAL_GATEWAY_GONE_RC"),
                lifted_constant("EVAL_INSTALL_GONE_MARKER"),
                lifted_constant("EVAL_TIMING_FILE"),
                lifted_constant("EVAL_SHAPE_FILE"),
                lifted_constant("EVAL_RUN_TAG_FILE"),
                lifted_constant("EVAL_WORKER_MEMORY_FILE"),
                lifted_constant("EVAL_PRIOR_PRS_FILE"),
                lifted_constant("EVAL_SCRATCH_READS_FILE"),
                lifted("unit_task_path"),
                lifted("finished_rep_count"),
                lifted("case_repetitions"),
                lifted("skip_unit"),
                lifted("run_one_unit"),
                PerCaseGradingTest.UNIT_STUBS,
                f"infra_lock_exempt() {{ return {0 if exempt else 1}; }}",
                'kubectl() { echo "apiVersion: v1"; }',
                "export KUBECONFIG=/shared/config",
                'uv() { echo "KUBECONFIG=${KUBECONFIG}"; echo "ran 1 task(s); results: /tmp/fake/run_1/results.json"; }',
                'run_one_unit ./tasks/x/task.yaml case-x 1 "" "" 1 >/dev/null 2>&1',
                'cat "${EVAL_LOG_DIR}/eval_case-x_rep1.log"',
                'echo "AFTER=${KUBECONFIG}"',
            ]
        )
        exempt = run_bash(body_for(True)).stdout
        self.assertRegex(exempt, r"KUBECONFIG=\S+/kubeconfig-case-x-rep1\n")
        # The export stays inside the unit's subshell in the real fan-out; here
        # it is enough that the shared file is not what the bench saw.
        self.assertNotIn("KUBECONFIG=/shared/config\n", exempt.split("AFTER=")[0])
        self.assertIn("KUBECONFIG=/shared/config", run_bash(body_for(False)).stdout)


class DeferredUnitsTest(unittest.TestCase):
    """A deferred case (deferred_case_rep_seconds, #5570) leaves the first phase's lanes and
    runs once the install's own first-run stage is done, from a launcher outside the job
    table. These hold which cases are deferred, that the launcher waits for `clear` and then
    launches, that its wait ends at EVAL_DEFERRED_STAGE_WAIT_SECONDS with the repetitions
    recorded as infrastructure, and that the join is bounded."""

    CONSTANT_NAMES = (
        "EVAL_DEFERRED_STAGE_POLL_SECONDS",
        "EVAL_DEFERRED_STAGE_WAIT_SECONDS",
        "EVAL_DEFERRED_RUN_SECONDS",
        "EVAL_DEFERRED_DONE_FILE",
        "EVAL_DEFERRED_ABANDONED_FILE",
        "EVAL_OWN_STAGE_UNAVAILABLE",
        "EVAL_OWN_STAGE_CLEAR",
        "EVAL_OWN_STAGE_PENDING",
        "EVAL_OWN_STAGE_UNREADABLE",
        "EVAL_OWN_STAGE_SCRIPT",
        "EVAL_PAUSE_AUDITS_POD_POLL_SECONDS",
        "EVAL_UNIT_LAUNCH_STAGGER_SECONDS",
        "EVAL_CANCEL_MARKER",
        "EVAL_DEFERRED_LOG_FILE",
        "EVAL_DEFERRED_EXIT_WAIT_SECONDS",
        "EVAL_DEFERRED_LOG_TAIL_LINES",
    )

    def constants(self, writable: bool = False) -> str:
        """The script's own values; `writable` drops `readonly` so a test can shorten a bound."""
        text = "\n".join(lifted_constant(name) for name in self.CONSTANT_NAMES)
        return text.replace("readonly ", "") if writable else text

    def matrix(self, *names: str) -> subprocess.CompletedProcess:
        body = "\n".join(
            [
                lifted("deferred_case_rep_seconds"),
                lifted("unit_state_lock"),
                lifted("deferred_cases_for_matrix"),
                "unit_phase() { echo 0; }",
                "first_queued_rep() { echo 1; }",
                "TASK_NAMES=(" + " ".join(names) + ")",
                'echo "DEFERRED=$(deferred_cases_for_matrix)"',
            ]
        )
        return run_bash(body)

    def test_the_presubmit_shape_defers_the_oobe_case(self):
        out = self.matrix("reliability-pdb-probe", "oobe-first-run-audits", "compliance-rbac-overgrant")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("DEFERRED=oobe-first-run-audits\n", out.stdout)

    def test_a_case_sharing_its_state_lock_keeps_it_in_the_first_phase(self):
        # The base nightly: the onboarding cases rewrite the markers the install's own stage
        # reads, and before the deferral the oobe case held the lock that kept them off it.
        out = self.matrix("bootstrap-discovery-fanout", "oobe-first-run-audits")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("DEFERRED=\n", out.stdout)
        self.assertIn("bootstrap-discovery-fanout shares its state lock (onboarding)", out.stderr)

    def test_a_case_not_named_is_never_deferred(self):
        out = self.matrix("reliability-pdb-probe", "compliance-rbac-overgrant")
        self.assertIn("DEFERRED=\n", out.stdout)

    def launcher(self, states: list[str], *, started_ago: int = 0, wait: int | None = None, owner: str = "$$",
                 abandoned: bool = False, cancelled: bool = False,
                 abandon_after_first: bool = False) -> subprocess.CompletedProcess:
        """run_deferred_units with own_stage_state answering `states` in turn (the last one
        repeats), launch_units and the not-run path stubbed to log what they were given."""
        body = "\n".join(
            [
                self.constants(writable=True),
                lifted("deferred_launcher_may_go"),
                lifted("deferred_launcher_gate"),
                lifted("run_deferred_units"),
                f"STATES=({' '.join(states)})",
                # A file, not a variable: run_deferred_units reads the state in $(...).
                'own_stage_state() { local i; i="$(cat "${TMPDIR}/n" 2>/dev/null || echo 0)"; '
                'echo $((i + 1)) > "${TMPDIR}/n"; [ "${i}" -lt "${#STATES[@]}" ] || i=$((${#STATES[@]} - 1)); echo "${STATES[i]}"; }',
                "sleep() { :; }",
                'launch_units() { echo "LAUNCH parallelism=$2 pause=$3 seq=${UNIT_SEQ} env=${IN_DEFERRED_LAUNCHER:-}"; '
                'printf "%s\\n" "$1" | sed "s/^/  QUEUED /"; '
                + ('touch "${STATE_DIR}/${EVAL_DEFERRED_ABANDONED_FILE}"; ' if abandon_after_first else "") + '}',
                'STATE_DIR="${TMPDIR}"',
                "UNIT_SEQ=4",
                "DEFERRED_UNIT_SEQ_BASE=40",
                *(['touch "${STATE_DIR}/${EVAL_DEFERRED_ABANDONED_FILE}"'] if abandoned else []),
                *(['touch "${STATE_DIR}/${EVAL_CANCEL_MARKER}"'] if cancelled else []),
                'record_unit_not_run() { echo "NOT-RUN $1 rep $2: $3"; : > "${TMPDIR}/$1.rep$2.end"; }',
                'finished_rep_count() { ls "${TMPDIR}/$1".rep*.end 2>/dev/null | wc -l | tr -d " "; }',
                "case_repetitions() { echo 3; }",
                'finish_case() { echo "GRADED $2"; }',
                "TASK_NAMES=(other oobe-first-run-audits)",
                "TASKS=(./tasks/other/task.yaml ./tasks/oobe-first-run-audits/task.yaml)",
                "DEFERRED_CASES=oobe-first-run-audits",
                "UNIT_QUEUE_DEFERRED=$'1 3000 1\\n2 3000 1\\n3 3000 1'",
                f"EVAL_FANOUT_STARTED_EPOCH=$(( $(date -u +%s) - {started_ago} ))",
                *([f"EVAL_DEFERRED_STAGE_WAIT_SECONDS={wait}"] if wait is not None else []),
                f"run_deferred_units {owner}",
                'echo "POLLS=$(cat "${TMPDIR}/n")"',
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            return subprocess.run(["bash", "-c", "set -uo pipefail\n" + body], capture_output=True, text=True,
                                  check=False, env={**os.environ, "TMPDIR": tmp})

    def test_it_waits_for_clear_then_launches_the_queue_one_at_a_time(self):
        out = self.launcher(["pending", "unreadable", "pending", "clear"])
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("POLLS=4\n", out.stdout)
        # Numbered past the main shell's units, whose local ports derive from the same counter, one
        # repetition per launch, each marked as the launcher's.
        # launch_units does the stagger itself and checks the launcher's gate after it.
        self.assertEqual(out.stdout.count("LAUNCH parallelism=1 pause=5 seq=40 env=1\n"), 3)
        self.assertEqual(out.stdout.count("QUEUED "), 3)
        self.assertNotIn("NOT-RUN", out.stdout)

    def test_with_nothing_to_read_the_stage_with_it_launches_at_once(self):
        # The case's own stack still waits for the stage, as before the deferral.
        out = self.launcher(["unavailable"])
        self.assertIn("POLLS=1\n", out.stdout)
        self.assertEqual(out.stdout.count("LAUNCH parallelism=1"), 3)

    def test_past_the_wait_it_records_each_repetition_and_grades_the_case_once(self):
        out = self.launcher(["pending"], started_ago=100, wait=50)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("LAUNCH", out.stdout)
        for rep in (1, 2, 3):
            self.assertIn(f"NOT-RUN oobe-first-run-audits rep {rep}: deferred: the install's own first-run stage was still pending", out.stdout)
        self.assertEqual(out.stdout.count("GRADED oobe-first-run-audits"), 1)
        self.assertIn("still pending", out.stderr)

    def test_after_the_join_gave_up_it_launches_and_records_nothing(self):
        for states, ago, wait in ((["clear"], 0, None), (["pending"], 100, 50)):
            with self.subTest(states=states):
                out = self.launcher(states, started_ago=ago, wait=wait, abandoned=True)
                self.assertEqual(out.returncode, 0, out.stderr)
                self.assertNotIn("LAUNCH", out.stdout)
                self.assertNotIn("NOT-RUN", out.stdout)
                self.assertNotIn("GRADED", out.stdout)

    def test_a_run_that_stops_waiting_mid_queue_starts_no_further_repetition(self):
        out = self.launcher(["clear"], abandon_after_first=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.count("LAUNCH "), 1)

    def test_a_stop_during_launch_units_own_pause_starts_nothing(self):
        """lapis2002's repro, with the real launch_units: a stop that lands during its minter budget
        pause, after the launcher's own check, must still start nothing (LAUNCH_GATE)."""
        with tempfile.TemporaryDirectory() as state:
            for stop, started in ((True, False), (False, True)):
                with self.subTest(stop=stop):
                    marker = pathlib.Path(state, "deferred-launcher.abandoned")
                    marker.unlink(missing_ok=True)
                    body = "\n".join([
                        self.constants(),
                        lifted("deferred_launcher_may_go"),
                        lifted("deferred_launcher_gate"),
                        lifted("launch_units"),
                        f"STATE_DIR={state}",
                        "TASK_NAMES=(oobe-first-run-audits)",
                        "TASKS=(./tasks/oobe-first-run-audits/task.yaml)",
                        'TASK_REUSE=("")', 'TASK_HAS_STACK=("")', 'TASK_STREAMS=("")',
                        "INFRA_IN_FLIGHT_MAX=2",
                        "unit_counts_toward_infra_limit() { return 1; }",
                        "unit_takes_infra_lock() { return 1; }",
                        "infra_lock_exempt() { return 0; }",
                        "case_repetitions() { echo 3; }",
                        "fence_live_cards() { :; }",
                        ('minter_budget_pause() { touch "${STATE_DIR}/${EVAL_DEFERRED_ABANDONED_FILE}"; }'
                         if stop else "minter_budget_pause() { :; }"),
                        'run_one_unit() { echo "STARTED $2 rep $3"; }',
                        "DEFERRED_LAUNCHER_OWNER=$$",
                        "LAUNCH_GATE=deferred_launcher_gate",
                        'launch_units "1 3000 0" 1 0',
                        "wait",
                    ])
                    out = run_bash(body)
                    self.assertEqual(out.returncode, 0, out.stderr)
                    self.assertEqual("STARTED oobe-first-run-audits rep 1" in out.stdout, started, out.stdout + out.stderr)

    def test_launch_units_without_a_gate_launches_as_before(self):
        body = lifted("launch_units")
        gate = body.index('if [ -n "${LAUNCH_GATE:-}" ]')
        self.assertLess(body.index('sleep "${pause}"'), gate, "the gate runs after the pauses")
        self.assertLess(body.index("minter_budget_pause"), gate)
        self.assertLess(gate, body.index("run_one_unit "))

    def test_a_cancelled_run_launches_and_records_nothing(self):
        for states, ago, wait in ((["clear"], 0, None), (["pending"], 100, 50)):
            with self.subTest(states=states):
                out = self.launcher(states, started_ago=ago, wait=wait, cancelled=True)
                self.assertNotIn("LAUNCH", out.stdout)
                self.assertNotIn("NOT-RUN", out.stdout)

    def test_a_clear_read_after_the_script_is_gone_launches_nothing(self):
        for states, ago, wait in ((["clear"], 0, None), (["pending"], 100, 50)):
            with self.subTest(states=states):
                out = self.launcher(states, started_ago=ago, wait=wait, owner="2147483646")
                self.assertNotIn("LAUNCH", out.stdout)
                self.assertNotIn("GRADED", out.stdout)

    def test_it_stops_when_the_script_that_started_it_is_gone(self):
        out = self.launcher(["pending"], owner="2147483646")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("LAUNCH", out.stdout)
        self.assertNotIn("NOT-RUN", out.stdout)

    def join_body(self, state: str, *lines: str, writable: bool = False) -> str:
        return "\n".join(
            [
                self.constants(writable=writable),
                lifted("deferred_launcher_log"),
                lifted("show_deferred_launcher_log"),
                lifted("finish_deferred_launcher_on_exit"),
                lifted("start_deferred_launcher"),
                lifted("join_deferred_launcher"),
                f"STATE_DIR={state}",
                "DEFERRED_CASES=oobe-first-run-audits",
                "UNIT_QUEUE_DEFERRED='1 3000 0'",
                "EVAL_FANOUT_STARTED_EPOCH=$(date -u +%s)",
                *lines,
            ]
        )

    def test_the_launcher_writes_its_done_file_and_the_join_returns(self):
        with tempfile.TemporaryDirectory() as state:
            out = run_bash(self.join_body(
                state,
                'run_deferred_units() { echo "ran for $1" > "${STATE_DIR}/ran"; }',
                "start_deferred_launcher",
                "join_deferred_launcher",
                'cat "${STATE_DIR}/ran"',
                '[ -e "${STATE_DIR}/${EVAL_DEFERRED_DONE_FILE}" ] && echo DONE',
            ))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("ran for ", out.stdout)
        self.assertIn("DONE\n", out.stdout)

    def test_a_failing_launcher_still_writes_its_done_file(self):
        with tempfile.TemporaryDirectory() as state:
            out = run_bash(self.join_body(
                state,
                "run_deferred_units() { exit 7; }",
                "start_deferred_launcher",
                "join_deferred_launcher",
                "echo JOINED",
            ))
        self.assertIn("JOINED\n", out.stdout)
        self.assertNotIn("going on without it", out.stderr)

    def test_the_launcher_does_not_hold_the_jobs_stdout_or_stderr(self):
        """bnaylor's review: a deferred unit still running after the script ends must not keep the
        Prow job open, so the launcher and its units write to their own log, not the job's pipes."""
        import time
        with tempfile.TemporaryDirectory() as state:
            body = self.join_body(
                state,
                'run_deferred_units() { echo LAUNCHER-OUT; echo LAUNCHER-ERR >&2; sleep 4; echo LATE; }',
                "start_deferred_launcher",
                "echo SCRIPT-DONE",
            )
            started = time.monotonic()
            out = subprocess.run(["bash", "-c", "set -uo pipefail\n" + body], capture_output=True, text=True,
                                 check=False, timeout=30)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 3, "the job's pipes closed while the launcher still ran")
            self.assertIn("SCRIPT-DONE", out.stdout)
            for line in ("LAUNCHER-OUT", "LAUNCHER-ERR", "LATE"):
                self.assertNotIn(line, out.stdout + out.stderr)
            time.sleep(5)
            log = pathlib.Path(state, "deferred-launcher.log").read_text(encoding="utf-8")
            for line in ("LAUNCHER-OUT", "LAUNCHER-ERR", "LATE"):
                self.assertIn(line, log)

    def test_the_join_prints_the_log_once_and_the_exit_does_not_repeat_it(self):
        with tempfile.TemporaryDirectory() as state:
            out = run_bash(self.join_body(
                state,
                'run_deferred_units() { echo FROM-THE-LAUNCHER; }',
                "start_deferred_launcher",
                "join_deferred_launcher",
                "finish_deferred_launcher_on_exit",
            ))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.count("FROM-THE-LAUNCHER"), 1)

    def test_the_exit_waits_only_its_bound_then_tails_the_log(self):
        import time
        with tempfile.TemporaryDirectory() as state:
            pathlib.Path(state, "deferred-launcher.log").write_text("".join(f"line {n}\n" for n in range(300)),
                                                                     encoding="utf-8")
            body = self.join_body(state, "EVAL_DEFERRED_EXIT_WAIT_SECONDS=2", "EVAL_DEFERRED_LOG_TAIL_LINES=5",
                                  "finish_deferred_launcher_on_exit", writable=True)
            started = time.monotonic()
            out = run_bash(body)
            elapsed = time.monotonic() - started
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertGreaterEqual(elapsed, 2)
        self.assertLess(elapsed, 6)
        self.assertIn("still running 2s into the exit", out.stderr)
        self.assertIn("line 299\n", out.stdout)
        self.assertNotIn("line 294\n", out.stdout)

    def test_the_exit_returns_once_the_launcher_is_done(self):
        import time
        with tempfile.TemporaryDirectory() as state:
            pathlib.Path(state, "deferred-launcher.done").touch()
            started = time.monotonic()
            out = run_bash(self.join_body(state, "finish_deferred_launcher_on_exit"))
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2)
        self.assertNotIn("still running", out.stderr)

    def test_the_exit_trap_waits_after_the_dashboard_and_before_the_heartbeat_stops(self):
        body = lifted("profile_and_dump_on_exit")
        wait = body.index("finish_deferred_launcher_on_exit")
        self.assertLess(body.index("publish_eval_dashboard"), wait)
        self.assertLess(wait, body.index('kill "${EVAL_HEARTBEAT_PID'))

    def test_the_join_gives_up_at_its_bound(self):
        with tempfile.TemporaryDirectory() as state:
            out = run_bash(self.join_body(
                state,
                "EVAL_DEFERRED_STAGE_WAIT_SECONDS=1",
                "EVAL_DEFERRED_RUN_SECONDS=1",
                "EVAL_FANOUT_STARTED_EPOCH=$(( $(date -u +%s) - 10 ))",
                "join_deferred_launcher",
                "echo JOINED",
                writable=True,
            ))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("JOINED\n", out.stdout)
        self.assertIn("going on without it", out.stderr)

    def test_a_join_that_gives_up_tells_the_launcher_to_stop(self):
        with tempfile.TemporaryDirectory() as state:
            out = run_bash(self.join_body(
                state,
                "EVAL_DEFERRED_STAGE_WAIT_SECONDS=1",
                "EVAL_DEFERRED_RUN_SECONDS=1",
                "EVAL_FANOUT_STARTED_EPOCH=$(( $(date -u +%s) - 10 ))",
                "join_deferred_launcher",
                '[ -e "${STATE_DIR}/${EVAL_DEFERRED_ABANDONED_FILE}" ] && echo MARKED',
                writable=True,
            ))
        self.assertIn("MARKED\n", out.stdout)

    def test_a_launcher_unit_does_not_grade_once_the_run_abandoned_it(self):
        with tempfile.TemporaryDirectory() as state:
            base = [
                self.constants(),
                lifted("finish_case"),
                f"STATE_DIR={state}",
                f"EVAL_GRADING_LOG={state}/grading.log",
                "EVAL_GRADING_LOG_FILE=grading.log",
                "lock_acquire() { :; }",
                "lock_release() { :; }",
                'grade_case() { echo "GRADED $2" >&2; }',
                "record_case() { :; }",
            ]
            for env, marker, graded in (("1", True, False), ("", True, True), ("1", False, True)):
                with self.subTest(env=env, marker=marker):
                    lines = [*base, f"IN_DEFERRED_LAUNCHER={env}"]
                    lines.append('touch "${STATE_DIR}/${EVAL_DEFERRED_ABANDONED_FILE}"' if marker
                                 else 'rm -f "${STATE_DIR}/${EVAL_DEFERRED_ABANDONED_FILE}"')
                    out = run_bash("\n".join([*lines, "finish_case ./tasks/x/task.yaml case-x"]))
                    self.assertEqual("GRADED case-x" in out.stderr, graded, out.stderr)

    def test_every_exit_abandons_the_launcher_before_anything_slow(self):
        body = lifted("profile_and_dump_on_exit")
        write = body.index('"${STATE_DIR}/${EVAL_DEFERRED_ABANDONED_FILE}"')
        # Right after the collector's signal, which stays first (tests/test_ci_replay_shadow.py).
        self.assertLess(body.index("signal_replay_shadow_collector"), write)
        self.assertLess(write, body.index("collect_bench_results"))

    def test_the_stage_wait_is_the_stacks_own_wait(self):
        # The case gave up at the stack's own_wait before the deferral; the launcher gives up at
        # the same point, counted from the same start.
        tf = (REPO_ROOT / "bench" / "tf" / "prebuilt" / "oobe-first-run-audits" / "main.tf").read_text(encoding="utf-8")
        own_wait = int(re.search(r"^\s*own_wait\s*=\s*(\d+)", tf, re.MULTILINE).group(1))
        wait = int(lifted_constant("EVAL_DEFERRED_STAGE_WAIT_SECONDS").split("=", 1)[1])
        self.assertEqual(wait, own_wait)

    def test_the_seq_base_clears_every_main_shell_unit(self):
        src = SCRIPT.read_text(encoding="utf-8")
        line = re.search(r"^DEFERRED_UNIT_SEQ_BASE=.*$", src, re.MULTILINE).group(0)
        # CLUSTER_TOTAL: the cases whose stack creates a GKE cluster, run last (#8819).
        for total in ("UNIT_TOTAL", "WRITER_TOTAL", "SCOPE_TOTAL", "CLUSTER_TOTAL", "UNIT_SEQ"):
            self.assertIn(total, line)
        # Set after the replay lane's live arm has numbered its units, before the launcher forks.
        self.assertLess(src.index("\nrun_replay_lane_live_arm\n"), src.index(line))
        self.assertLess(src.index(line), src.index("\nstart_deferred_launcher\n"))

    def test_with_no_deferred_queue_nothing_starts_or_waits(self):
        with tempfile.TemporaryDirectory() as state:
            out = run_bash(self.join_body(
                state,
                "UNIT_QUEUE_DEFERRED=''",
                "run_deferred_units() { echo RAN; }",
                "start_deferred_launcher",
                "join_deferred_launcher",
                'ls "${STATE_DIR}"',
                "echo END",
            ))
        self.assertEqual(out.stdout, "END\n")

    def test_own_stage_state_refuses_without_a_project_context(self):
        for setup, why in (
            ("PROJECT_ID=''; AGENT_CLUSTER_CONTEXT=gke_p_z_c; TARGET_NAMESPACE=ns", "no project"),
            ("PROJECT_ID=p; AGENT_CLUSTER_CONTEXT=gke_other_z_c; TARGET_NAMESPACE=ns", "a context outside the project"),
        ):
            with self.subTest(why=why):
                out = run_bash("\n".join([
                    self.constants(),
                    lifted("own_stage_state"),
                    'kubectl() { echo "SHOULD-NOT-RUN"; }',
                    "ready_gateway_pod() { echo pod-0; }",
                    setup,
                    "own_stage_state",
                ]))
                self.assertEqual(out.stdout, "unavailable\n")

    def test_own_stage_state_passes_clear_and_pending_and_nothing_else(self):
        for answer, expected in (("clear", "clear"), ("pending", "pending"), ("Traceback", "unreadable"), ("", "unreadable")):
            with self.subTest(answer=answer):
                out = run_bash("\n".join([
                    self.constants(),
                    lifted_constant("EVAL_GATEWAY_CONTAINER"),
                    lifted_constant("EVAL_GATEWAY_PYTHON"),
                    lifted_constant("EVAL_GATEWAY_HOME"),
                    lifted_constant("EVAL_SANDBOX_EXEC_TIMEOUT"),
                    lifted_constant("EVAL_PAUSE_AUDITS_POD_WAIT_SECONDS"),
                    lifted("own_stage_state"),
                    f"SCRIPT_DIR={REPO_ROOT / 'hack'}",
                    "PROJECT_ID=p; AGENT_CLUSTER_CONTEXT=gke_p_z_c; TARGET_NAMESPACE=ns",
                    "ready_gateway_pod() { echo pod-0; }",
                    f'kubectl() {{ cat >/dev/null; printf "%s" "{answer}"; }}',
                    "own_stage_state",
                ]))
                self.assertEqual(out.stdout, expected + "\n", out.stderr)

    def test_own_stage_state_reads_with_the_cases_own_script(self):
        path = re.search(r'"(.*)"', lifted_constant("EVAL_OWN_STAGE_SCRIPT")).group(1)
        self.assertTrue((REPO_ROOT / path).is_file())


if __name__ == "__main__":
    unittest.main()

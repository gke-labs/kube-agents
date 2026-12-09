"""The cases whose stack creates a GKE cluster run last, against the script's real text.

A bench-created cluster's Cluster Agent is on the front door's roster from the
reconcile after the stack's apply until the one after its destroy, so a case
recorded meanwhile records a roster the replay lane never sends (#8448).
hack/ci-eval-pr.sh therefore puts such a case in phase 3 (unit_phase), launched
after every other unit. The functions and blocks are lifted out of the script
and run, as test_ci_eval_scope_hold.py does.
"""

import pathlib
import re
import subprocess
import unittest

import eval_rosters
from test_ci_eval_fanout import lifted, lifted_constant

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "hack" / "ci-eval-pr.sh"
BENCH_DIR = REPO_ROOT / "bench"
TF_ROOT = BENCH_DIR / "tf"
TASKS_DIR = BENCH_DIR / "tasks"
# The nightly cases that create a cluster of their own on every run (#8448).
OWN_CLUSTER_CASES = {"tpu-nap-limit-unset", "nap-multifamily-node-affinity"}
# The case whose stack creates a cluster only when no seeded cluster is reused.
REUSING_CASE = "gpu-stress-test-diagnosis"
STACK_LINE = re.compile(r"^\s*stack:\s*[\"']?([^\"'\s]+)", re.M)
# An independent statement of what creates a cluster, for the shell to agree with.
CLUSTER_RESOURCE = re.compile(r'^resource\s+"google_container_cluster"', re.M)
CLUSTER_MODULE = re.compile(r'^\s*source\s*=\s*"(\.\./)+modules/cluster"', re.M)
QUEUE_START = "# A replay-lane safety case runs its live arm in the first phase's own queue,"
QUEUE_END = "LIVE_TOTAL="
NAMES_START = 'CLUSTER_STACK_NAMES=""\n'
NAMES_END = "\n[ -z \"${CLUSTER_STACK_NAMES}\" ]"


def run_bash(body: str) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", "set -uo pipefail\n" + body], capture_output=True, text=True, check=False)


def block(start: str, end: str) -> str:
    text = SCRIPT.read_text(encoding="utf-8")
    at = text.index(start)
    return text[at:text.index(end, at)]


def registered_stacks() -> dict[str, str]:
    """Every registered case with a stack: case id -> stack."""
    out = {}
    for case in eval_rosters.presubmit_cases() + eval_rosters.nightly_cases():
        match = STACK_LINE.search((TASKS_DIR / case / "task.yaml").read_text(encoding="utf-8"))
        if match:
            out[case] = match.group(1)
    return out


def creates_cluster(stack: str, reuse: bool) -> bool:
    text = "".join(p.read_text(encoding="utf-8") for p in sorted((TF_ROOT / stack).glob("*.tf")))
    return bool(CLUSTER_RESOURCE.search(text)) or (not reuse and bool(CLUSTER_MODULE.search(text)))


def shell_cluster_names(cases: list[str], reuse: str) -> list[str]:
    """CLUSTER_STACK_NAMES as the script builds it over these cases."""
    tasks = " ".join(f"tasks/{c}/task.yaml" for c in cases)
    names = " ".join(cases)
    reuses = " ".join(f'"{reuse}"' for _ in cases)
    body = "\n".join(
        [
            lifted_constant("STACK_CLUSTER_RESOURCE_RE"),
            lifted_constant("STACK_CLUSTER_MODULE_RE"),
            f'BENCH_DIR="{BENCH_DIR}"',
            lifted("task_stack"),
            lifted("stack_creates_cluster"),
            f"TASKS=({tasks})",
            f"TASK_NAMES=({names})",
            f"TASK_REUSE=({reuses})",
            block(NAMES_START, NAMES_END),
            'echo "${CLUSTER_STACK_NAMES}"',
        ]
    )
    proc = run_bash(body)
    if proc.returncode != 0:
        raise AssertionError(proc.stderr)
    return [n for n in proc.stdout.strip().split(",") if n]


class UnitPhaseTest(unittest.TestCase):
    def phase(self, name: str) -> str:
        body = "\n".join(
            [
                lifted("unit_phase"),
                "SCOPE_EXCLUDE_NAMES=",
                "SCOPE_HOLD_NAMES=held-cluster",
                "INJECT_LANE_REQUESTING=writer-cluster",
                "STOPPED_ASK_CASES=",
                "WRITES_ALONE_CASES=",
                "CLUSTER_STACK_NAMES=cluster,writer-cluster,held-cluster",
                f"unit_phase {name}",
            ]
        )
        return run_bash(body).stdout.strip()

    def test_a_cluster_creating_case_is_phase_3(self):
        self.assertEqual(self.phase("cluster"), "3")
        self.assertEqual(self.phase("cluste"), "0")

    def test_a_writer_or_a_holding_case_keeps_its_phase(self):
        self.assertEqual(self.phase("writer-cluster"), "1")
        self.assertEqual(self.phase("held-cluster"), "2")


class ClusterStackNamesTest(unittest.TestCase):
    def test_the_shell_names_every_registered_cluster_creating_case(self):
        stacks = registered_stacks()
        cases = sorted(stacks)
        for reuse, flag in (("", False), ("true", True)):
            with self.subTest(reuse=reuse):
                want = sorted(c for c in cases if creates_cluster(stacks[c], flag))
                self.assertEqual(sorted(shell_cluster_names(cases, reuse)), want)
                self.assertTrue(OWN_CLUSTER_CASES <= set(want), want)

    def test_a_reused_seeded_cluster_is_not_a_created_one(self):
        self.assertIn(REUSING_CASE, shell_cluster_names([REUSING_CASE], ""))
        self.assertEqual(shell_cluster_names([REUSING_CASE], "true"), [])

    def test_a_stackless_case_creates_none(self):
        stackless = next(c for c in eval_rosters.nightly_cases() if c not in registered_stacks())
        self.assertEqual(shell_cluster_names([stackless], ""), [])


class QueueTest(unittest.TestCase):
    def queues(self, phases: dict[str, int]) -> dict[str, set]:
        script = "\n".join(
            [
                lifted_constant("REPLAY_LANE_SAFETY_ARMS"),
                lifted_constant("EVAL_REPLAY_LANE_SAFETY_CASES_FILE"),
                "EVAL_REPETITIONS=3",
                "REPLAY_LANE_SAFETY_NAMES=",
                "TASK_NAMES=(case-a case-b case-c)",
                "TASKS=(a b c)",
                "unit_cost_hint() { echo 0; }",
                'unit_phase() { case "$1" in ' + "".join(f"{k}) echo {v} ;; " for k, v in phases.items()) + "*) echo 0 ;; esac; }",
                lifted("case_repetitions"),
                lifted("first_queued_rep"),
                block(QUEUE_START, QUEUE_END),
                'printf "MAIN\\n%s\\nWRITERS\\n%s\\nCLUSTER\\n%s\\nEND\\n" "${UNIT_QUEUE}" "${UNIT_QUEUE_WRITERS}" "${UNIT_QUEUE_CLUSTER}"',
            ]
        )
        proc = run_bash(script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out, section = {}, None
        for line in proc.stdout.splitlines():
            if line in ("MAIN", "WRITERS", "CLUSTER", "END"):
                section = line
                out.setdefault(section, set())
            elif line:
                rep, _, idx = line.split()
                out[section].add((int(idx), int(rep)))
        return out

    def test_a_cluster_creating_case_leaves_the_first_phase_for_its_own_queue(self):
        queues = self.queues({"case-b": 3})
        self.assertEqual(queues["MAIN"], {(i, r) for i in (0, 2) for r in (1, 2, 3)})
        self.assertEqual(queues["CLUSTER"], {(1, r) for r in (1, 2, 3)})
        self.assertEqual(queues["WRITERS"], set())


class LaunchOrderTest(unittest.TestCase):
    def test_the_cluster_queue_launches_after_every_other_phase(self):
        text = SCRIPT.read_text(encoding="utf-8")
        cluster = text.index('launch_units "${UNIT_QUEUE_CLUSTER}"')
        for earlier in (
            'launch_units "${UNIT_QUEUE}"',
            'launch_units "${UNIT_QUEUE_WRITERS}"',
            "for SCOPE_LINE in ${SCOPE_EXCLUDE_LINES[@]",
            "for SCOPE_LINE in ${SCOPE_HOLD_LINES[@]",
            'scope_hold_restore "${SCOPE_CASE}"',
        ):
            with self.subTest(earlier=earlier):
                self.assertLess(text.index(earlier), cluster)
        self.assertLess(cluster, text.index("\nstop_chain_audits_watch\n"))
        self.assertIn("CLUSTER_TOTAL", text[text.index('profile_begin "task fan-out:'):].splitlines()[0])


if __name__ == "__main__":
    unittest.main()

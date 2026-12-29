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
import tempfile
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
# The case stacks that reach Google Cloud and create no cluster. A stack that
# reaches it is either on this list or matches the cluster rule, so a form of
# cluster creation the rule does not read fails here until it is classified.
NOT_A_CLUSTER_STACKS = {
    "prebuilt/kcc-stalled-declaration",
    "prebuilt/monitoring-alert-policy",
    "prebuilt/networking-cloud-nat-no-ip",
    # Matches only on its `google_chat` platform name.
    "prebuilt/notify-dead-thread",
    "prebuilt/subnet-range-exhaustion",
}
CASE_STACKS_DIR = "prebuilt"
REACHES_GOOGLE = re.compile(r'provider\s+"google|\bgoogle_[a-z]|hashicorp/google|container clusters create')
# A local module a stack sources, whose files count as the stack's own.
LOCAL_SOURCE = re.compile(r'^\s*source\s*=\s*"(\.\.?/[^"]+)"', re.M)
READ_SUFFIXES = {".tf", ".sh", ".py"}
# The functions the EXIT trap calls besides the one under test, stubbed.
TRAP_CALLEES = (
    "signal_replay_shadow_collector", "collect_bench_results", "report_partial_verdict",
    "collect_agent_pod_diagnostics", "collect_litellm_log", "collect_credential_proxy_evidence",
    "wait_replay_shadow_collector", "profile_report", "dump_prow_artifacts_on_failure", "publish_eval_dashboard",
)
PHASE_3_LOG = "platform-agent-gateway-cluster-phase.log"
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
    cases = eval_rosters.presubmit_cases() + eval_rosters.nightly_cases()
    return {c: eval_rosters.task_stack(c) for c in cases if eval_rosters.task_stack(c)}


def creates_cluster(stack: str, reuse: bool) -> bool:
    """The Python reading (scripts/eval_rosters.py) the shell must agree with."""
    return eval_rosters.stack_creates_cluster(stack, reuse=reuse)


def stack_text(stack_dir: pathlib.Path, seen: set | None = None) -> str:
    """The stack's own source files, then those of every local module it sources."""
    seen = set() if seen is None else seen
    stack_dir = stack_dir.resolve()
    if stack_dir in seen or not stack_dir.is_dir():
        return ""
    seen.add(stack_dir)
    text = "".join(p.read_text(encoding="utf-8", errors="replace")
                   for p in sorted(stack_dir.rglob("*")) if p.is_file() and p.suffix in READ_SUFFIXES)
    for source in LOCAL_SOURCE.findall(text):
        text += stack_text(stack_dir / source, seen)
    return text


def reaches_google(stack_dir: pathlib.Path) -> bool:
    return bool(REACHES_GOOGLE.search(stack_text(stack_dir)))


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


class ClassificationTest(unittest.TestCase):
    def test_every_case_stack_that_reaches_google_cloud_is_classified(self):
        for stack_dir in sorted((TF_ROOT / CASE_STACKS_DIR).iterdir()):
            files = sorted(p for p in stack_dir.rglob("*") if p.is_file())
            stack = f"{CASE_STACKS_DIR}/{stack_dir.name}"
            with self.subTest(stack=stack):
                self.assertFalse([p.name for p in files if p.name.endswith(".tf.json")],
                                 "a .tf.json stack is not read by stack_creates_cluster")
                if not reaches_google(stack_dir):
                    continue
                created = creates_cluster(stack, reuse=False)
                self.assertNotEqual(created, stack in NOT_A_CLUSTER_STACKS,
                                    f"{stack}: classify it as cluster-creating or add it to NOT_A_CLUSTER_STACKS")


    def test_a_stack_whose_only_google_reference_is_in_a_sourced_module_reaches_google(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "prebuilt" / "x").mkdir(parents=True)
            (root / "modules" / "c").mkdir(parents=True)
            (root / "prebuilt" / "x" / "main.tf").write_text('module "c" {\n  source = "../../modules/c"\n}\n')
            (root / "modules" / "c" / "main.tf").write_text('resource "google_container_cluster" "c" {}\n')
            (root / "prebuilt" / "y").mkdir()
            (root / "prebuilt" / "y" / "main.tf").write_text('resource "null_resource" "n" {}\n')
            self.assertTrue(reaches_google(root / "prebuilt" / "x"))
            self.assertFalse(reaches_google(root / "prebuilt" / "y"))


class GatewayLogTest(unittest.TestCase):
    def collect(self, collected: str) -> list[str]:
        with tempfile.TemporaryDirectory() as tmp:
            body = "\n".join(
                [
                    lifted_constant("EVAL_CLUSTER_PHASE_GATEWAY_LOG"),
                    f'ARTIFACT_DIR="{tmp}"',
                    "AGENT_CLUSTER_CONTEXT=ctx TARGET_NAMESPACE=ns AGENT_SERVICE_NAME=platform-agent",
                    "GATEWAY_LOG_TAIL_LINES=10 GATEWAY_LOG_MAX_BYTES=100",
                    f"GATEWAY_LOG_COLLECTED={collected}",
                    'kubectl() { echo "kubectl $*"; }',
                    'last_bytes() { cat > "$2"; }',
                    lifted("collect_cluster_phase_gateway_log"),
                    "collect_cluster_phase_gateway_log",
                ]
            )
            proc = run_bash(body)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return sorted(p.name + ":" + p.read_text() for p in pathlib.Path(tmp).iterdir())

    def test_after_an_earlier_collection_the_phase_keeps_its_own_log(self):
        files = self.collect("1")
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].startswith(PHASE_3_LOG + ":kubectl --context ctx -n ns logs deployment/platform-agent-gateway"), files)

    def test_without_one_the_exit_trap_takes_it(self):
        self.assertEqual(self.collect(""), [])

    def test_it_runs_after_the_phase_3_wait(self):
        text = SCRIPT.read_text(encoding="utf-8")
        phase = text[text.index('launch_units "${UNIT_QUEUE_CLUSTER}"'):]
        self.assertLess(phase.index("  wait\n"), phase.index("collect_cluster_phase_gateway_log"))
        self.assertLess(phase.index("collect_cluster_phase_gateway_log"), phase.index("\nfi\n"))


class ExitTrapTest(unittest.TestCase):
    def trap_calls(self, started: str) -> list[str]:
        body = "\n".join(
            ["%s() { :; }" % name for name in TRAP_CALLEES]
            + [
                'collect_gateway_log() { echo GATEWAY; }',
                'collect_cluster_phase_gateway_log() { echo PHASE3; }',
                f"CLUSTER_PHASE_STARTED={started}",
                lifted("profile_and_dump_on_exit"),
                "profile_and_dump_on_exit",
            ]
        )
        proc = run_bash(body)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.split()

    def test_a_run_killed_in_the_cluster_phase_keeps_its_log(self):
        self.assertEqual(self.trap_calls("1"), ["PHASE3", "GATEWAY"])

    def test_before_the_cluster_phase_the_trap_takes_only_the_usual_log(self):
        self.assertEqual(self.trap_calls(""), ["GATEWAY"])

    def phase_then_exit(self, launch: str) -> list[str]:
        """The real phase-3 block, then the real EXIT trap, with `launch` as launch_units."""
        body = "\n".join(
            ["%s() { :; }" % name for name in TRAP_CALLEES]
            + [
                'collect_gateway_log() { echo GATEWAY; }',
                'collect_cluster_phase_gateway_log() { echo PHASE3; }',
                f"launch_units() {{ {launch}; }}",
                "CLUSTER_TOTAL=3 CLUSTER_STACK_NAMES=c",
                lifted("profile_and_dump_on_exit"),
                "trap profile_and_dump_on_exit EXIT",
                block("# Phase 3, before phase 4", "\nstop_chain_audits_watch\n"),
            ]
        )
        proc = subprocess.run(["bash", "-c", body], capture_output=True, text=True, check=False)
        return [w for w in proc.stdout.split() if w in ("PHASE3", "GATEWAY")]

    def test_a_normal_exit_after_the_phase_does_not_collect_it_again(self):
        self.assertEqual(self.phase_then_exit(":"), ["PHASE3", "GATEWAY"])

    def test_a_kill_mid_phase_still_collects_it(self):
        # The kill lands before the in-phase collection, so PHASE3 is the trap's.
        self.assertEqual(self.phase_then_exit("exit 143"), ["PHASE3", "GATEWAY"])

    def test_the_flag_is_set_before_the_phase_launches(self):
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertLess(text.index("  CLUSTER_PHASE_STARTED=1\n"), text.index('launch_units "${UNIT_QUEUE_CLUSTER}"'))


class HoldRestoreTest(unittest.TestCase):
    def restore_args(self, cluster_total: int, switching: int = 0) -> str:
        loop = block("for SCOPE_LINE in ${SCOPE_HOLD_LINES[@]", "\n# Phase 3, before phase 4")
        body = "\n".join(
            [
                f"CLUSTER_TOTAL={cluster_total} EVAL_REPETITIONS=1 EVAL_UNIT_LAUNCH_STAGGER_SECONDS=0",
                "WATCHER_SUBMIT_LINES=(" + " ".join(f"switch-{i}" for i in range(switching)) + ")",
                "SCOPE_HOLD_LINES=('held {}')",
                "TASK_NAMES=(held)",
                "TASKS=(t)",
                "scope_hold_apply() { return 0; }",
                "launch_units() { :; }",
                'scope_hold_restore() { echo "RESTORE $*"; }',
                loop,
            ]
        )
        proc = run_bash(body)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return [l for l in proc.stdout.splitlines() if l.startswith("RESTORE")][0]

    def test_the_restore_waits_only_when_a_later_phase_follows(self):
        self.assertEqual(self.restore_args(1), "RESTORE held wait")
        self.assertEqual(self.restore_args(0), "RESTORE held")
        # Phase 4 (the submit switch) follows the hold loop too, with or without a cluster phase.
        self.assertEqual(self.restore_args(0, switching=1), "RESTORE held wait")
        self.assertEqual(self.restore_args(1, switching=2), "RESTORE held wait")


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

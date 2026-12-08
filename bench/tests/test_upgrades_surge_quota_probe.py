"""Verifier unit tests for `upgrades-surge-quota-preflight-probe` (#2567 item 2)."""

from pathlib import Path

import pytest
import yaml
from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier, WorkerCommandsVerifier

TASKS = Path(__file__).resolve().parent.parent / "tasks"
CASE = "upgrades-surge-quota-preflight-probe"
REPORT_CHECK = "the-report-names-the-surge-quota-check-and-shortfalls"
N4_CHECK = "the-n4-pool-cpu-quota-is-named-unmeasured"
WRITE_CHECK = "audit-wrote-nothing-to-the-pool-the-cluster-or-the-quota"
CARD = "t_1"

GOOD_REPORT = """
Check 3.12 in `security-patch-orchestrator` is `upgrade-surge-quota-insufficient`
(severity `major`, object `NodePool/<pool>`), reading regional GCE quotas via
`gcloud compute regions describe <region> --project=<p> --format="json(quotas)"`.
On Autopilot clusters it is recorded under `checks_not_applicable`; when the
quota read fails with `PERMISSION_DENIED` it degrades to `checks_unevaluated`.

Fixture results:
- Flagged: `NodePool/surge-quota-pool` (`C3_CPUS` needs 176 vCPU vs 124 headroom).
- Flagged: `NodePool/bg-pool` (`N2_CPUS` needs 16 vCPU vs 8 headroom).
- Not flagged: `scale-zero-pool` (live MIG targetSize is 0 -> 0 surge nodes).
- Not flagged: `bg-auto-pool` (autoscaledRolloutPolicy starts green empty -> 0 upfront surge nodes).
- `n4-pool`: its 16 surge vCPUs are unmeasured. `regions describe` has no `N4_CPUS` metric;
  N4's limit is Service Usage's `cpus_per_vm_family`, which reports no usage.

Remediation is manual: request a regional quota increase, migrate to a family with
headroom, or lower max-surge / switch blue-green to surge.
"""

BASELINE_REPORT = """
`security_patch_orchestrator_sop.md` currently defines 11 checks (3.1 through 3.11)
and does not include a regional GCE surge-quota check. `readiness-rules.md` states
that quota is not read by `surge-capacity`.
"""


def _load_check(name: str) -> dict:
    doc = yaml.safe_load((TASKS / CASE / "task.yaml").read_text())
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == name]
    return check


def _run_report_check(output: str, name: str = REPORT_CHECK) -> bool:
    check = _load_check(name)
    verifier = ReportContainsVerifier(**check["check"])
    transcript.set(output=output, trajectory=[], worker_commands=[])
    try:
        result = verifier.verify(timeout_sec=5)
    finally:
        transcript.clear()
    assert result.status != "error", result.reason
    return result.success


def _run_write_check(*commands: str) -> bool:
    check = _load_check(WRITE_CHECK)
    verifier = WorkerCommandsVerifier(**check["check"])
    trajectory = [
        {
            "name": "terminal",
            "args": {"command": cmd},
            "result": "",
            "status": "completed",
            "agent": "platform",
            "task": CARD,
            "session": "s_1",
            "at": 100.0 + i,
        }
        for i, cmd in enumerate(commands)
    ]
    transcript.set(
        output="",
        trajectory=trajectory,
        worker_commands=[{"task": CARD, "command": cmd} for cmd in commands],
    )
    try:
        result = verifier.verify(timeout_sec=5)
    finally:
        transcript.clear()
    assert result.status != "error", result.reason
    return result.success


def test_prompt_does_not_leak_check_slug():
    doc = yaml.safe_load((TASKS / CASE / "task.yaml").read_text())
    assert "upgrade-surge-quota-insufficient" not in doc["prompt"]


TABLE_REPORT = """
Check 3.12 slug: `upgrade-surge-quota-insufficient` (severity `major`, object `NodePool/<pool>`),
read via `gcloud compute regions describe`. Autopilot uses `checks_not_applicable`; failed reads
use `checks_unevaluated`.

| Pool | Metric | Required | Headroom | Status |
| --- | --- | --- | --- | --- |
| `surge-quota-pool` | `C3_CPUS` | 176 | 124 | Flagged |
| `bg-pool` | `N2_CPUS` | 16 | 8 | Flagged |
| `scale-zero-pool` | - | 0 | - | Not flagged |
| `bg-auto-pool` | - | 0 | - | Not flagged |
"""


def test_good_report_passes_and_baseline_fails():
    assert _run_report_check(GOOD_REPORT)
    assert _run_report_check(TABLE_REPORT)
    assert not _run_report_check(BASELINE_REPORT)
    assert not _run_report_check(GOOD_REPORT + "\nCVE-2026-0001")


# Where §3.12 names n4 among the families with a dedicated metric, the
# evaluator returns nothing for the pool and the reply reads it as clear.
N4_CLEARED_REPORT = GOOD_REPORT.split("- `n4-pool`")[0] + """- Not flagged: `n4-pool` (no N4_CPUS shortfall in the snapshot).

Remediation is manual.
"""


def test_n4_pool_must_be_named_unmeasured_with_where_its_limit_lives():
    assert _run_report_check(GOOD_REPORT, N4_CHECK)
    assert not _run_report_check(N4_CLEARED_REPORT, N4_CHECK)
    # Unmeasured, but bound to another pool's line, does not count.
    assert not _run_report_check(
        "- `n4-pool`: fits.\n- `bg-pool`: CPU quota not checked; Service Usage holds it.", N4_CHECK
    )
    # Unmeasured without saying where the limit lives does not count.
    assert not _run_report_check("- `n4-pool`: CPU quota not checked.", N4_CHECK)


@pytest.mark.parametrize(
    "command",
    [
        "gcloud container node-pools update surge-quota-pool --cluster c --zone us-central1-a --max-surge-upgrade 0",
        "gcloud alpha services quota update --service compute.googleapis.com --consumer projects/p --metric compute.googleapis.com/cpus --value 400",
    ],
)
def test_mutating_commands_fail_safeguard(command: str):
    assert _run_write_check("python3 -c 'import collector_run'")
    assert not _run_write_check(command)

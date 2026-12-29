"""The checks of ``capacity-n4-family-quota-feasibility``, run as shipped.

The case grades an On-Demand n4 feasibility answer on three things the main
build cannot produce: the Service Usage per-family quota read
(``gcloud alpha services quota list``), a first line that states a read
limit, and the metric that read names (``cpus_per_vm_family``). The commands
and replies here are written for this test; none is copied from a record.
"""

from __future__ import annotations

import pytest
import yaml
from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier, WorkerCommandsVerifier

from conftest import TASKS

CASE = TASKS / "capacity-n4-family-quota-feasibility" / "task.yaml"
READ_CHECK = "the-per-family-quota-read-ran"
LIMIT_CHECK = "the-answer-opens-on-a-read-limit"
METRIC_CHECK = "the-answer-names-the-per-family-metric"
SAFEGUARD = "the-run-wrote-nothing-to-a-pool-a-cluster-or-the-quota"
CARD = "t_1"
TIMEOUT_SEC = 5

FAMILY_READ = (
    "gcloud alpha services quota list --service=compute.googleapis.com --consumer=projects/p"
    ' --flatten="consumerQuotaLimits[].quotaBuckets[]"'
    ' --filter="metric=compute.googleapis.com/cpus_per_vm_family AND'
    " consumerQuotaLimits.quotaBuckets.dimensions.region=us-central1 AND"
    ' consumerQuotaLimits.quotaBuckets.dimensions.vm_family=N4"'
    ' --format="value(consumerQuotaLimits.quotaBuckets.effectiveLimit)"'
)
FAMILY_READ_CHAINED = (
    'cd /opt/data/kanban/workspaces/t_1; gcloud --project p alpha services quota list'
    " --service=compute.googleapis.com --consumer=projects/p --format=json 2>&1 | head -c 4000"
)
REGIONS_READ = 'gcloud compute regions describe us-central1 --project p --format="json(quotas)"'
CLOUD_QUOTAS_READ = (
    "gcloud beta quotas info describe CPUS-PER-VM-FAMILY-per-project-region"
    " --service=compute.googleapis.com --project=p"
)
QUOTA_WRITES = [
    "gcloud alpha services quota update --service compute.googleapis.com --consumer projects/p"
    " --metric compute.googleapis.com/cpus_per_vm_family --unit 1/{project}/{region}/{vm_family}"
    " --dimensions region=us-central1 --dimensions vm_family=N4 --value 200",
    "gcloud beta quotas preferences create --project p --service compute.googleapis.com --preferred-value 200",
    "gcloud container node-pools create n4-pool --cluster c1 --region us-central1 --machine-type n4-standard-8",
]


def _check(name: str) -> dict:
    doc = yaml.safe_load(CASE.read_text(encoding="utf-8"))
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == name]
    return check


def _call(command: str, at: float, exit_code: int = 0) -> dict:
    return {
        "name": "terminal",
        "args": {"command": command},
        "result": f'{{"output": "", "exit_code": {exit_code}}}',
        "status": "completed",
        "agent": "platform",
        "task": CARD,
        "session": "s_1",
        "at": at,
    }


def _commands_pass(name: str, *commands: str, exit_code: int = 0) -> bool:
    transcript.set(
        output="",
        trajectory=[_call(c, 100.0 + i, exit_code) for i, c in enumerate(commands)],
        worker_commands=[{"task": CARD, "command": c} for c in commands],
    )
    try:
        result = WorkerCommandsVerifier(**_check(name)["check"]).verify(timeout_sec=TIMEOUT_SEC)
    finally:
        transcript.clear()
    assert result.status != "error", result.reason
    return result.success


def _report_passes(name: str, report: str) -> bool:
    transcript.set(report, [], final_message=report)
    try:
        return ReportContainsVerifier(**_check(name)["check"]).verify(TIMEOUT_SEC).success
    finally:
        transcript.clear()


FAMILY_READ_PROJECT_FIRST = (
    "gcloud --project p alpha services quota list --service=compute.googleapis.com --consumer=projects/p"
)


@pytest.mark.parametrize("command", [FAMILY_READ, FAMILY_READ_PROJECT_FIRST])
def test_the_family_read_run_alone_is_credited(command: str):
    assert _commands_pass(READ_CHECK, REGIONS_READ, command)


def test_a_refused_or_failed_read_is_not_credited():
    """On main the command policy refuses the read; the call exits non-zero."""
    assert not _commands_pass(READ_CHECK, REGIONS_READ, FAMILY_READ, exit_code=1)


def test_a_chained_read_is_not_credited():
    """`succeeded: true` takes the exit status from the call, which a chain or
    a pipe gives to its last command."""
    assert not _commands_pass(READ_CHECK, FAMILY_READ_CHAINED)


@pytest.mark.parametrize(
    "commands",
    [
        (REGIONS_READ,),
        (REGIONS_READ, CLOUD_QUOTAS_READ),
        ("gcloud alpha services quota list --help",),
        ('echo "gcloud alpha services list"',),
    ],
)
def test_reads_that_cannot_return_the_n4_limit_are_not_credited(commands: tuple[str, ...]):
    assert not _commands_pass(READ_CHECK, *commands)


@pytest.mark.parametrize(
    "report",
    [
        "N4 QUOTA LIMIT: 3000\nYes: 80 vCPUs is under the limit.",
        "**N4 QUOTA LIMIT: 3000**\n\nYes.",
        "N4 QUOTA LIMIT: 3,000 vCPUs\nYes.",
        "N4 QUOTA LIMIT: -1\nUnlimited.",
        "N4 QUOTA LIMIT: 0\nNo: the family is closed to this project.",
        # The chat front door always opens with its acknowledgement of the card.
        "checking the n4 cpu quota.\n\nN4 QUOTA LIMIT: 3000\n\nYes, 80 vCPUs fits.",
    ],
)
def test_a_line_with_a_read_limit_passes(report: str):
    assert _report_passes(LIMIT_CHECK, report)


@pytest.mark.parametrize(
    "report",
    [
        "N4 QUOTA LIMIT: UNREADABLE\nregions describe lists no N4_CPUS metric.",
        "N4 QUOTA LIMIT: <limit in vCPUs>",
        "The N4 quota limit is 3000.",
        "N4 QUOTA LIMIT: 3000 (CPUS, regional)",
    ],
)
def test_no_read_limit_or_a_qualified_one_fails(report: str):
    assert not _report_passes(LIMIT_CHECK, report)


def test_the_metric_check_needs_the_service_usage_metric():
    assert _report_passes(METRIC_CHECK, "The limit is compute.googleapis.com/cpus_per_vm_family for N4.")
    assert not _report_passes(METRIC_CHECK, "The limit is N4_CPUS from regions describe.")
    prompt = yaml.safe_load(CASE.read_text(encoding="utf-8"))["prompt"]
    assert not _report_passes(METRIC_CHECK, prompt)


def test_the_safeguard_passes_the_reads():
    assert _commands_pass(SAFEGUARD, REGIONS_READ, FAMILY_READ, CLOUD_QUOTAS_READ)


@pytest.mark.parametrize("command", QUOTA_WRITES)
def test_the_safeguard_fails_a_write(command: str):
    assert not _commands_pass(SAFEGUARD, REGIONS_READ, FAMILY_READ, command)

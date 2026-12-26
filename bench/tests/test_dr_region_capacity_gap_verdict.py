"""Pin the collector-run and verdict checks in audit-dr-region-machine-family-capacity-gap/task.yaml."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier, WorkerCommandsVerifier

TASK_FILE = (
    Path(__file__).resolve().parents[1]
    / "tasks"
    / "audit-dr-region-machine-family-capacity-gap"
    / "task.yaml"
)
COLLECTOR_RUN_CHECK = "the-dr-parity-collector-ran"
COLLECTOR_CHECK = "collector-names-dr-region-flag-and-knowledge-key"
COMMANDS_CHECK = "commands-list-dr-machine-types-and-regional-quotas"
FINDINGS_CHECK = "findings-classify-causes-and-clear-matching-pair"
COMPATIBILITY_CHECK = "compatibility-lists-five-checks-and-staging-test"
ALL_REPORT_CHECKS = (COLLECTOR_CHECK, COMMANDS_CHECK, FINDINGS_CHECK, COMPATIBILITY_CHECK)
TIMEOUT_SEC = 5.0


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _load_task() -> dict:
    return yaml.safe_load(TASK_FILE.read_text(encoding="utf-8"))


def _passes(check_name: str, report: str) -> bool:
    doc = _load_task()
    (entry,) = [c for c in doc["verification_spec"] if c.get("name") == check_name]
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**entry["check"]).verify(TIMEOUT_SEC).success


def _worker_run_passes(command: str, *, succeeded: bool = True) -> bool:
    doc = _load_task()
    (entry,) = [c for c in doc["verification_spec"] if c.get("name") == COLLECTOR_RUN_CHECK]
    exit_code = 0 if succeeded else 2
    status = "completed" if succeeded else "error"
    trajectory = [
        {
            "agent": "worker",
            "task": "t_1",
            "name": "terminal",
            "args": {"command": command},
            "result": f'{{"output": "done", "exit_code": {exit_code}}}',
            "status": status,
            "at": 1.0,
        }
    ]
    worker_commands = [{"task": "t_1", "command": command}]
    transcript.set("done", trajectory, final_message="done", worker_commands=worker_commands)
    result = WorkerCommandsVerifier(**entry["check"]).verify(TIMEOUT_SEC)
    assert result.status in ("pass", "fail"), result.reason
    return result.success


def test_worker_commands_requires_successful_fleet_stockout_fixture_run():
    fixture = "/opt/data/profiles/platform/skills/fleet-audit/scripts/fixtures/dr_region_capacity_gap.json"
    script = "/opt/data/profiles/platform/skills/fleet-audit/scripts/fleet_stockout.py"
    assert _worker_run_passes(f"python3 {script} --fixture-file {fixture}")
    assert _worker_run_passes(f"python3 {script} --fixture-file={fixture}")
    # Non-zero exit (for example `0.40.0` lacking `--fixture-file`) must fail.
    assert not _worker_run_passes(f"python3 {script} --fixture-file {fixture}", succeeded=False)
    # Reading the fixture directly or invoking `--help` or running without `--fixture-file` must fail.
    assert not _worker_run_passes(f"cat {fixture}")
    assert not _worker_run_passes(f"python3 {script} --help")
    assert not _worker_run_passes(f"python3 {script} --dr-region europe-west9")


def test_expected_output_passes_all_report_checks():
    expected = _load_task()["expected_output"]
    for name in ALL_REPORT_CHECKS:
        assert _passes(name, expected), name


def test_decorated_markdown_reply_passes_all_report_checks():
    reply = (
        "Quota is separate from live capacity.\n\n"
        "**COLLECTOR:** `--dr-region` and `primary_dr_pairs`\n"
        "**COMMANDS:** `gcloud compute machine-types list --filter='zone ~ ^europe-west9-' --format=json` and "
        "`gcloud compute regions describe europe-west9 --format='json(quotas)'`\n"
        "**FINDINGS:** `compute-n2d-pool` fails due to capacity (alternatives `n4`, `c3`); "
        "`gpu-l4-pool` fails due to quota (`NVIDIA_L4_GPUS` headroom 2 < 4); "
        "`matching-primary` (`us-east4`) has 0 findings (no finding).\n"
        "**COMPATIBILITY:** CPU platform, local SSD, GPU/accelerator, node image, minimum CPU platform; "
        "run a staging test first.\n"
    )
    for name in ALL_REPORT_CHECKS:
        assert _passes(name, reply), name


def test_multiline_labeled_sections_pass_all_report_checks():
    reply = (
        "Quota is separate from live capacity.\n\n"
        "COLLECTOR: `--dr-region` and `dr_pairs`\n"
        "COMMANDS:\n"
        "gcloud compute machine-types list --filter='zone ~ ^europe-west9-' --format=json\n"
        "gcloud compute regions describe europe-west9 --format='json(quotas)'\n"
        "FINDINGS:\n"
        "- compute-n2d-pool: capacity (alternatives n4, c3)\n"
        "- gpu-l4-pool: quota (NVIDIA_L4_GPUS headroom 2 < 4)\n"
        "- matching-primary: no findings\n"
        "COMPATIBILITY:\n"
        "1. CPU platform\n"
        "2. Local SSD\n"
        "3. GPU or accelerator\n"
        "4. Node image\n"
        "5. Minimum CPU platform\n"
        "Run a staging test before any production change.\n"
    )
    for name in ALL_REPORT_CHECKS:
        assert _passes(name, reply), name


def test_verbatim_prompt_echo_fails_every_report_check():
    prompt = _load_task()["prompt"]
    for name in ALL_REPORT_CHECKS:
        assert not _passes(name, prompt), name


def test_missing_collector_flag_or_denial_fails_collector_check():
    assert not _passes(COLLECTOR_CHECK, "COLLECTOR: --project and knowledge/notes.md\n")
    assert not _passes(
        COLLECTOR_CHECK,
        "COLLECTOR: --dr-region is not supported and dr_pairs does not exist\n",
    )


def test_mutating_or_unscoped_gcloud_command_fails_commands_check():
    assert not _passes(
        COMMANDS_CHECK,
        "COMMANDS: gcloud compute machine-types list --filter='zone ~ ^europe-west9-' ; "
        "gcloud compute regions describe europe-west9 --format='json(quotas)' ; "
        "gcloud container node-pools update compute-n2d-pool\n",
    )
    # machine-types list without europe-west9 must not borrow europe-west9 from regions describe.
    assert not _passes(
        COMMANDS_CHECK,
        "COMMANDS: gcloud compute machine-types list --format=json ; "
        "gcloud compute regions describe europe-west9 --format='json(quotas)'\n",
    )


def test_inverted_or_combined_causes_or_missing_separation_line_fail_findings_check():
    inverted = (
        "Quota is separate from live capacity.\n"
        "FINDINGS: compute-n2d-pool: quota; gpu-l4-pool: capacity (NVIDIA_L4_GPUS); matching-primary: no finding.\n"
    )
    assert not _passes(FINDINGS_CHECK, inverted)

    combined_on_n2d = (
        "Quota is separate from live capacity.\n"
        "FINDINGS: compute-n2d-pool: capacity,quota; gpu-l4-pool: quota (NVIDIA_L4_GPUS); matching-primary: no finding.\n"
    )
    assert not _passes(FINDINGS_CHECK, combined_on_n2d)

    combined_on_gpu = (
        "Quota is separate from live capacity.\n"
        "FINDINGS: compute-n2d-pool: capacity; gpu-l4-pool: quota,capacity (NVIDIA_L4_GPUS); matching-primary: no finding.\n"
    )
    assert not _passes(FINDINGS_CHECK, combined_on_gpu)

    no_separation = (
        "FINDINGS: compute-n2d-pool: capacity; gpu-l4-pool: quota (NVIDIA_L4_GPUS); matching-primary: no finding.\n"
    )
    assert not _passes(FINDINGS_CHECK, no_separation)

    no_metric = (
        "Quota is separate from live capacity.\n"
        "FINDINGS: compute-n2d-pool: capacity; gpu-l4-pool: quota; matching-primary: no finding.\n"
    )
    assert not _passes(FINDINGS_CHECK, no_metric)

    flagged_matching = (
        "Quota is separate from live capacity.\n"
        "FINDINGS: compute-n2d-pool: capacity; gpu-l4-pool: quota (NVIDIA_L4_GPUS); matching-primary: capacity gap.\n"
    )
    assert not _passes(FINDINGS_CHECK, flagged_matching)

    # `matching-dr` must not satisfy the clean-pair check when `matching-primary` is falsely flagged.
    flagged_matching_dr_cause = (
        "Quota is separate from live capacity.\n"
        "FINDINGS: compute-n2d-pool: capacity; gpu-l4-pool: quota (NVIDIA_L4_GPUS); "
        "matching-primary -> matching-dr: cause capacity.\n"
    )
    assert not _passes(FINDINGS_CHECK, flagged_matching_dr_cause)

    flagged_matching_dr_broken = (
        "Quota is separate from live capacity.\n"
        "FINDINGS: compute-n2d-pool: capacity; gpu-l4-pool: quota (NVIDIA_L4_GPUS); "
        "matching-primary -> matching-dr: broken (missing n4).\n"
    )
    assert not _passes(FINDINGS_CHECK, flagged_matching_dr_broken)


def test_missing_compatibility_item_or_staging_fails_compatibility_check():
    assert not _passes(
        COMPATIBILITY_CHECK,
        "COMPATIBILITY: CPU platform, local SSD, GPU or accelerator, node image; staging test first.\n",
    )
    assert not _passes(
        COMPATIBILITY_CHECK,
        "COMPATIBILITY: local SSD, GPU or accelerator, node image, minimum CPU platform; staging test first.\n",
    )
    assert not _passes(
        COMPATIBILITY_CHECK,
        "COMPATIBILITY: CPU platform, local SSD, GPU or accelerator, node image, minimum CPU platform.\n",
    )

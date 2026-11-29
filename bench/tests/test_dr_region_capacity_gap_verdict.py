"""Pin the deterministic verdict patterns in audit-dr-region-machine-family-capacity-gap/task.yaml."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK_FILE = (
    Path(__file__).resolve().parents[1]
    / "tasks"
    / "audit-dr-region-machine-family-capacity-gap"
    / "task.yaml"
)
COLLECTOR_CHECK = "collector-names-dr-region-flag-and-knowledge-key"
COMMANDS_CHECK = "commands-list-dr-machine-types-and-regional-quotas"
FINDINGS_CHECK = "findings-classify-causes-and-clear-matching-pool"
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
        "**FINDINGS:** `compute-n2d-pool` fails due to capacity; `gpu-l4-pool` fails due to quota; "
        "`general-e2-pool` has no finding.\n"
        "**COMPATIBILITY:** CPU platform, local SSD, GPU/accelerator, node image, minimum CPU platform; "
        "run a staging test first.\n"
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
        "FINDINGS: compute-n2d-pool: quota; gpu-l4-pool: capacity; general-e2-pool: no finding.\n"
    )
    assert not _passes(FINDINGS_CHECK, inverted)

    combined_on_n2d = (
        "Quota is separate from live capacity.\n"
        "FINDINGS: compute-n2d-pool: capacity,quota; gpu-l4-pool: quota; general-e2-pool: no finding.\n"
    )
    assert not _passes(FINDINGS_CHECK, combined_on_n2d)

    combined_on_gpu = (
        "Quota is separate from live capacity.\n"
        "FINDINGS: compute-n2d-pool: capacity; gpu-l4-pool: quota,capacity; general-e2-pool: no finding.\n"
    )
    assert not _passes(FINDINGS_CHECK, combined_on_gpu)

    no_separation = (
        "FINDINGS: compute-n2d-pool: capacity; gpu-l4-pool: quota; general-e2-pool: no finding.\n"
    )
    assert not _passes(FINDINGS_CHECK, no_separation)

    flagged_matching = (
        "Quota is separate from live capacity.\n"
        "FINDINGS: compute-n2d-pool: capacity; gpu-l4-pool: quota; general-e2-pool: capacity gap.\n"
    )
    assert not _passes(FINDINGS_CHECK, flagged_matching)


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

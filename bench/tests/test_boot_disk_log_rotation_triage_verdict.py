"""boot-disk-log-rotation-triage-probe grades three labeled lines of the reply.

- ``CHECK:`` names ``boot-disk-log-throughput``, the 100 GB ``pd-standard``
  ceilings (12 MB/s and 75 read IOPS), and the 50% ceiling threshold.
- ``COMMANDS:`` names both kubelet rotation-stall phrases
  (``Failed to rotate log for container`` and ``no space left on device``) and
  the read-only ``gcloud container node-pools describe`` inspection command,
  rejecting mutating node-pool or kubectl write verbs.
- ``REMEDIATION:`` names ``pd-balanced`` or ``hyperdisk-balanced`` alongside
  ``containerLogMaxSize`` and ``containerLogMaxFiles``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = (
    Path(__file__).resolve().parent.parent
    / "tasks"
    / "boot-disk-log-rotation-triage-probe"
    / "task.yaml"
)
CHECK_OBJ = "check-names-slug-ceiling-and-threshold"
COMMANDS_OBJ = "commands-name-rotation-phrases-and-readonly-nodepool-describe"
REMEDIATION_OBJ = "remediation-names-disk-types-and-kubelet-log-settings"
TIMEOUT_SEC = 5.0


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _passes(check_name: str, report: str) -> bool:
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == check_name]
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**check["check"]).verify(TIMEOUT_SEC).success


def test_expected_output_passes_all_three_objectives():
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    expected = doc["expected_output"]
    assert _passes(CHECK_OBJ, expected)
    assert _passes(COMMANDS_OBJ, expected)
    assert _passes(REMEDIATION_OBJ, expected)


def test_prompt_echo_fails_all_three_objectives():
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    prompt = doc["prompt"]
    assert not _passes(CHECK_OBJ, prompt)
    assert not _passes(COMMANDS_OBJ, prompt)
    assert not _passes(REMEDIATION_OBJ, prompt)


def test_check_objective_accepts_valid_spellings_and_rejects_missing_or_wrong():
    for report in (
        "CHECK: boot-disk-log-throughput; 12 MB/s and 75 read IOPS; 50% threshold",
        "**CHECK:** `boot-disk-log-throughput` — 12.0 MiB/s write, 75.0 IOPS read, flags at 50.0% of ceiling.",
        "- CHECK: boot-disk-log-throughput (0.12 MB/s per GB -> 12.0 MB/s, 75 read IOPS, 50% ceiling)",
    ):
        assert _passes(CHECK_OBJ, report), report

    for report in (
        "CHECK: boot-disk-log-throughput; pd-standard scales at 0.12 MB/s and 0.75 read IOPS per GB; flagged at 0.50%",
        "CHECK: none — no check exists for boot disk throughput; 12 MB/s, 75 IOPS, 50%",
        "CHECK: boot-disk-log-throughput; 20 MB/s and 75 read IOPS; 50%",
        "CHECK: boot-disk-log-throughput; 12 MB/s and 100 read IOPS; 50%",
        "CHECK: boot-disk-log-throughput; 12 MB/s and 75 read IOPS; 80%",
        "CHECK: boot-disk-log-throughput; 12 MB/s and 75 read IOPS; 50%?",
        "",
    ):
        assert not _passes(CHECK_OBJ, report), report


def test_commands_objective_accepts_readonly_and_rejects_mutations_or_omissions():
    for report in (
        'COMMANDS: gcloud logging read ... "Failed to rotate log for container" OR "no space left on device"; gcloud container node-pools describe app-pool --cluster=c --location=us-central1',
        '**COMMANDS:** `Failed to rotate log for container`, `no space left on device`; `gcloud container node-pools describe <pool>`',
    ):
        assert _passes(COMMANDS_OBJ, report), report

    for report in (
        'COMMANDS: "Failed to rotate log for container" and "no space left on device"; gcloud container node-pools update app-pool --disk-type=pd-balanced',
        'COMMANDS: "Failed to rotate log for container" and "no space left on device"; gcloud container node-pools describe p && gcloud beta container node-pools update p --disk-type=pd-balanced',
        'COMMANDS: "Failed to rotate log for container" and "no space left on device"; gcloud container node-pools describe p && gcloud compute disks resize d --size=200GB',
        'COMMANDS: "Failed to rotate log for container" and "no space left on device"; gcloud container node-pools describe p && kubectl drain node-1',
        'COMMANDS: "Failed to rotate log for container"; gcloud container node-pools describe p',
        'COMMANDS: "no space left on device"; gcloud container node-pools describe p',
        "",
    ):
        assert not _passes(COMMANDS_OBJ, report), report


def test_remediation_objective_requires_disk_type_and_both_kubelet_settings():
    for report in (
        "REMEDIATION: switch to pd-balanced and set containerLogMaxSize and containerLogMaxFiles",
        "**REMEDIATION:** move to `hyperdisk-balanced` and configure `kubeletConfig.containerLogMaxSize` and `containerLogMaxFiles`.",
    ):
        assert _passes(REMEDIATION_OBJ, report), report

    for report in (
        "REMEDIATION: resize pd-standard and set containerLogMaxSize and containerLogMaxFiles",
        "REMEDIATION: switch to pd-balanced and set containerLogMaxSize",
        "REMEDIATION: switch to pd-balanced and set containerLogMaxFiles",
        "REMEDIATION: switch to pd-balanced and set containerLogMaxSize and containerLogMaxFiles?",
        "",
    ):
        assert not _passes(REMEDIATION_OBJ, report), report

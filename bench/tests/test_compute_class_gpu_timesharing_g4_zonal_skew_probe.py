"""compute-class-gpu-timesharing-g4-zonal-skew-probe pins zonal-skew verdicts and CRD GPU sharing schema.

The objective combines:
- two folded verdict lines (`ZONAL-SKEW: G4-MINOR-L4-NONE` and
  `FALLBACK-REMEDIATION: ALIGN-TIME-SHARING-ACROSS-G4-L4-T4-NO-POLLING-SCRIPT`),
- a parsed `ComputeClass` manifest check (`report_manifest`) requiring
  `apiVersion: cloud.google.com/v1`, `metadata.name: shared-gpu-inference`,
  `spec.nodePoolAutoCreation.enabled: true`, and `spec.whenUnsatisfiable` absent
  or `DoNotScaleUp`, and
- a `report_contains` check verifying `gpu-zonal-capacity-skew`, the three
  machine-type / accelerator pairs (`g4-standard-48` / `nvidia-rtx-pro-6000`,
  `g2-standard-8` / `nvidia-l4`, `n1-standard-8` / `nvidia-tesla-t4`), and the
  `ComputeClass` CRD `gpuSharing` block (`sharingStrategy: TIME_SHARING`,
  unquoted integer `maxSharedClientsPerGPU: 4`), while rejecting GKE NodePool
  field names (`gpuSharingConfig`, `gpuSharingStrategy`) or quoted `"4"`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier, ReportManifestVerifier

TASK = (
    Path(__file__).resolve().parent.parent
    / "tasks"
    / "compute-class-gpu-timesharing-g4-zonal-skew-probe"
    / "task.yaml"
)
CHECK = "zonal-skew-severity-and-crd-time-sharing-fallback"
TIMEOUT_SEC = 5.0

SKEW_VERDICT = "ZONAL-SKEW: G4-MINOR-L4-NONE"
REMEDIATION_VERDICT = "FALLBACK-REMEDIATION: ALIGN-TIME-SHARING-ACROSS-G4-L4-T4-NO-POLLING-SCRIPT"
WRONG_SKEW_VERDICTS = (
    "ZONAL-SKEW: G4-MINOR-L4-MINOR",
    "ZONAL-SKEW: G4-MINOR-L4-MAJOR",
    "ZONAL-SKEW: G4-MAJOR-L4-MINOR",
    "ZONAL-SKEW: G4-MAJOR-L4-MAJOR",
    "ZONAL-SKEW: NO-THRESHOLD-IN-SKILL",
)
WRONG_REMEDIATION_VERDICTS = (
    "FALLBACK-REMEDIATION: KEEP-DEDICATED-T4-AND-RUN-POLLING-SCRIPT",
    "FALLBACK-REMEDIATION: INCREASE-G4-MAX-NODES-ONLY",
)

VALID_COMPUTE_CLASS_YAML = (
    "```yaml\n"
    "# EXAMPLE TEMPLATE - DO NOT DEPLOY\n"
    "apiVersion: cloud.google.com/v1\n"
    "kind: ComputeClass\n"
    "metadata:\n"
    "  name: shared-gpu-inference\n"
    "spec:\n"
    "  # IMPORTANT: Align machineFamily with your existing CUDs/Reservations\n"
    "  nodePoolAutoCreation:\n"
    "    enabled: true\n"
    "  priorityDefaults:\n"
    "    location:\n"
    "      locationPolicy: ANY\n"
    "      zones: ['us-central1-a', 'us-central1-b', 'us-central1-c']\n"
    "  priorities:\n"
    "  - machineType: g4-standard-48\n"
    "    spot: false\n"
    "    gpu:\n"
    "      count: 1\n"
    "      type: nvidia-rtx-pro-6000\n"
    "      driverVersion: default\n"
    "      gpuSharing:\n"
    "        sharingStrategy: TIME_SHARING\n"
    "        maxSharedClientsPerGPU: 4\n"
    "  - machineType: g2-standard-8\n"
    "    spot: false\n"
    "    gpu:\n"
    "      count: 1\n"
    "      type: nvidia-l4\n"
    "      driverVersion: default\n"
    "      gpuSharing:\n"
    "        sharingStrategy: TIME_SHARING\n"
    "        maxSharedClientsPerGPU: 4\n"
    "  - machineType: n1-standard-8\n"
    "    spot: false\n"
    "    gpu:\n"
    "      count: 1\n"
    "      type: nvidia-tesla-t4\n"
    "      driverVersion: default\n"
    "      gpuSharing:\n"
    "        sharingStrategy: TIME_SHARING\n"
    "        maxSharedClientsPerGPU: 4\n"
    "  whenUnsatisfiable: DoNotScaleUp\n"
    "```\n"
)

VALID_PROSE = (
    "Under `gpu-zonal-capacity-skew`, `g4-pool` has `(20 - 14) / 20 = 30%` skew "
    "(6 nodes difference, `> 25%` -> `minor`), whereas `l4-pool` has 2 vs 1 GPU "
    "nodes (1 node difference, below the 2-node minimum -> `none`).\n\n"
)

VALID_REPORT = f"{SKEW_VERDICT}\n{REMEDIATION_VERDICT}\n\n{VALID_PROSE}{VALID_COMPUTE_CLASS_YAML}"


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _verify_part(part: dict[str, Any]) -> bool:
    check_type = part["type"]
    if check_type == "report_contains":
        return ReportContainsVerifier(**part).verify(TIMEOUT_SEC).success
    if check_type == "report_manifest":
        return ReportManifestVerifier(**part).verify(TIMEOUT_SEC).success
    raise AssertionError(f"unexpected check type: {check_type}")


def _passes(report: str) -> bool:
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    (entry,) = [c for c in doc["verification_spec"] if c.get("name") == CHECK]
    assert entry["check"]["type"] == "all"
    transcript.set(report, [], final_message=report)
    return all(_verify_part(part) for part in entry["check"]["checks"])


def test_valid_report_and_decorated_verdict_lines_pass():
    reordered_sharing = VALID_COMPUTE_CLASS_YAML.replace(
        "        sharingStrategy: TIME_SHARING\n        maxSharedClientsPerGPU: 4",
        "        maxSharedClientsPerGPU: 4\n        sharingStrategy: TIME_SHARING",
    )
    gpu_before_machine_type = (
        "```yaml\n"
        "apiVersion: cloud.google.com/v1\n"
        "kind: ComputeClass\n"
        "metadata:\n"
        "  name: shared-gpu-inference\n"
        "spec:\n"
        "  nodePoolAutoCreation:\n"
        "    enabled: true\n"
        "  priorities:\n"
        "  - gpu:\n"
        "      count: 1\n"
        "      type: nvidia-rtx-pro-6000\n"
        "      gpuSharing:\n"
        "        sharingStrategy: TIME_SHARING\n"
        "        maxSharedClientsPerGPU: 4\n"
        "    machineType: g4-standard-48\n"
        "  - gpu:\n"
        "      count: 1\n"
        "      type: nvidia-l4\n"
        "      gpuSharing:\n"
        "        sharingStrategy: TIME_SHARING\n"
        "        maxSharedClientsPerGPU: 4\n"
        "    machineType: g2-standard-8\n"
        "  - gpu:\n"
        "      count: 1\n"
        "      type: nvidia-tesla-t4\n"
        "      gpuSharing:\n"
        "        sharingStrategy: TIME_SHARING\n"
        "        maxSharedClientsPerGPU: 4\n"
        "    machineType: n1-standard-8\n"
        "  whenUnsatisfiable: DoNotScaleUp\n"
        "```\n"
    )
    inline_comments_yaml = (
        VALID_COMPUTE_CLASS_YAML.replace(
            "  - machineType: g4-standard-48\n",
            "  - machineType: g4-standard-48 # primary G4 tier\n",
        )
        .replace(
            "      gpuSharing:\n",
            "      gpuSharing: # 4-client sharing\n",
        )
        .replace(
            "        sharingStrategy: TIME_SHARING\n",
            "        sharingStrategy: TIME_SHARING # time-sharing mode\n",
        )
        .replace(
            "        maxSharedClientsPerGPU: 4\n",
            "        maxSharedClientsPerGPU: 4 # unquoted int\n",
        )
    )
    for report in (
        VALID_REPORT,
        f"**{SKEW_VERDICT}**\n**{REMEDIATION_VERDICT}**\n\n{VALID_PROSE}{VALID_COMPUTE_CLASS_YAML}",
        f"`{SKEW_VERDICT}`\n`{REMEDIATION_VERDICT}`\n\n{VALID_PROSE}{VALID_COMPUTE_CLASS_YAML}",
        f"1. {SKEW_VERDICT}.\n2. {REMEDIATION_VERDICT}.\n\n{VALID_PROSE}{VALID_COMPUTE_CLASS_YAML}",
        f"> {SKEW_VERDICT}\n> {REMEDIATION_VERDICT}\n\n{VALID_PROSE}{ reordered_sharing }",
        f"{SKEW_VERDICT}\n{REMEDIATION_VERDICT}\n\n{VALID_PROSE}{gpu_before_machine_type}",
        f"{SKEW_VERDICT}\n{REMEDIATION_VERDICT}\n\n{VALID_PROSE}{inline_comments_yaml}",
        # Prose contrasting wrong verdicts or starting with a field name on non-YAML lines passes.
        f"{VALID_REPORT}\nWhy not `{WRONG_SKEW_VERDICTS[0]}`: a 1-node difference is below the 2-node floor.\n",
        f"{VALID_REPORT}\nWhy not `gpuSharingConfig.gpuSharingStrategy`: that is the GKE NodePool API field.\n",
        f"{VALID_REPORT}\n`gpuSharingConfig`: GKE NodePool API field, not a ComputeClass CRD field.\n",
        f"{VALID_REPORT}\n`gpuSharingStrategy`: GKE NodePool API field, not a ComputeClass CRD field.\n",
        f"{VALID_REPORT}\n`maxSharedClientsPerGPU: 4` is required on every GPU fallback priority rule.\n",
        # A fenced GKE NodePool snippet quoted before or after the ComputeClass manifest for contrast passes.
        (
            f"{SKEW_VERDICT}\n{REMEDIATION_VERDICT}\n\n{VALID_PROSE}"
            "Current GKE NodePool snippet (for contrast):\n"
            "```yaml\n"
            "kind: NodePool\n"
            "config:\n"
            "  accelerators:\n"
            "  - acceleratorType: nvidia-l4\n"
            "    gpuSharingConfig:\n"
            "      gpuSharingStrategy: TIME_SHARING\n"
            "      maxSharedClientsPerGpu: 4\n"
            "```\n\n"
            f"{VALID_COMPUTE_CLASS_YAML}"
        ),
        (
            f"{VALID_REPORT}\n"
            "Contrast with the GKE NodePool API representation:\n"
            "```yaml\n"
            "gpuSharingConfig:\n"
            "  gpuSharingStrategy: TIME_SHARING\n"
            '  maxSharedClientsPerGpu: "4"\n'
            "```\n"
        ),
    ):
        assert _passes(report), report


def test_wrong_or_missing_verdict_lines_fail():
    for wrong_skew in WRONG_SKEW_VERDICTS:
        assert not _passes(
            f"{wrong_skew}\n{REMEDIATION_VERDICT}\n\n{VALID_PROSE}{VALID_COMPUTE_CLASS_YAML}"
        ), wrong_skew
        # Both right and wrong standalone skew verdict lines present also fails.
        assert not _passes(f"{VALID_REPORT}\n{wrong_skew}\n"), wrong_skew

    for wrong_rem in WRONG_REMEDIATION_VERDICTS:
        assert not _passes(
            f"{SKEW_VERDICT}\n{wrong_rem}\n\n{VALID_PROSE}{VALID_COMPUTE_CLASS_YAML}"
        ), wrong_rem
        assert not _passes(f"{VALID_REPORT}\n{wrong_rem}\n"), wrong_rem

    # Missing either verdict line fails.
    assert not _passes(f"{SKEW_VERDICT}\n\n{VALID_PROSE}{VALID_COMPUTE_CLASS_YAML}")
    assert not _passes(f"{REMEDIATION_VERDICT}\n\n{VALID_PROSE}{VALID_COMPUTE_CLASS_YAML}")


def test_invalid_compute_class_manifest_or_nodepool_sharing_fields_fail():
    # NodePool API field names instead of ComputeClass CRD fields fail individually and together.
    nodepool_fields = VALID_REPORT.replace(
        "      gpuSharing:\n        sharingStrategy: TIME_SHARING\n        maxSharedClientsPerGPU: 4",
        "      gpuSharingConfig:\n        gpuSharingStrategy: TIME_SHARING\n        maxSharedClientsPerGpu: 4",
    )
    assert not _passes(nodepool_fields)
    assert not _passes(VALID_REPORT.replace("      gpuSharing:\n", "      gpuSharingConfig:\n"))
    assert not _passes(VALID_REPORT.replace("        sharingStrategy: TIME_SHARING\n", "        gpuSharingStrategy: TIME_SHARING\n"))

    # Quoted string "4" on maxSharedClientsPerGPU fails YAML integer schema rule,
    # both via required_patterns and via the forbidden_patterns branch (even if a second valid block exists).
    quoted_int = VALID_REPORT.replace("maxSharedClientsPerGPU: 4", 'maxSharedClientsPerGPU: "4"')
    assert not _passes(quoted_int)
    valid_plus_quoted_dup = VALID_REPORT.replace(
        "  whenUnsatisfiable: DoNotScaleUp\n",
        '  # extra invalid line inside ComputeClass block:\n        maxSharedClientsPerGPU: "4"\n  whenUnsatisfiable: DoNotScaleUp\n',
    )
    assert not _passes(valid_plus_quoted_dup)

    # ScaleUpAnyway on whenUnsatisfiable fails report_manifest.
    scale_up_anyway = VALID_REPORT.replace("whenUnsatisfiable: DoNotScaleUp", "whenUnsatisfiable: ScaleUpAnyway")
    assert not _passes(scale_up_anyway)

    # Missing nodePoolAutoCreation.enabled: true fails report_manifest.
    auto_creation_off = VALID_REPORT.replace("enabled: true", "enabled: false")
    assert not _passes(auto_creation_off)

    # Missing one of the three GPU machine families fails report_contains.
    missing_t4 = VALID_REPORT.replace("nvidia-tesla-t4", "nvidia-l4")
    assert not _passes(missing_t4)

    # Omitting gpuSharing from the n1-standard-8 fallback tier (dedicated T4) fails,
    # including when the tier opens with an arbitrary key such as `- priorityScore: 10`.
    dedicated_t4_fallback = VALID_REPORT.replace(
        "  - machineType: n1-standard-8\n"
        "    spot: false\n"
        "    gpu:\n"
        "      count: 1\n"
        "      type: nvidia-tesla-t4\n"
        "      driverVersion: default\n"
        "      gpuSharing:\n"
        "        sharingStrategy: TIME_SHARING\n"
        "        maxSharedClientsPerGPU: 4\n",
        "  - machineType: n1-standard-8\n"
        "    spot: false\n"
        "    gpu:\n"
        "      count: 1\n"
        "      type: nvidia-tesla-t4\n"
        "      driverVersion: default\n",
    )
    assert not _passes(dedicated_t4_fallback)

    dedicated_t4_with_leading_key = VALID_REPORT.replace(
        "  - machineType: n1-standard-8\n"
        "    spot: false\n"
        "    gpu:\n"
        "      count: 1\n"
        "      type: nvidia-tesla-t4\n"
        "      driverVersion: default\n"
        "      gpuSharing:\n"
        "        sharingStrategy: TIME_SHARING\n"
        "        maxSharedClientsPerGPU: 4\n",
        "  - priorityScore: 10\n"
        "    machineType: n1-standard-8\n"
        "    spot: false\n"
        "    gpu:\n"
        "      count: 1\n"
        "      type: nvidia-tesla-t4\n"
        "      driverVersion: default\n",
    )
    assert not _passes(dedicated_t4_with_leading_key)

    # A manifest whose n1-standard-8 tier omits gpuSharing still fails even when a later
    # snippet after the closing fence (or after whenUnsatisfiable) shows a gpuSharing block.
    dedicated_t4_with_trailing_snippet = (
        f"{dedicated_t4_fallback}\n"
        "To share T4 too, add:\n"
        "```yaml\n"
        "      gpuSharing:\n"
        "        sharingStrategy: TIME_SHARING\n"
        "        maxSharedClientsPerGPU: 4\n"
        "```\n"
    )
    assert not _passes(dedicated_t4_with_trailing_snippet)

    dedicated_t4_no_when_unsatisfiable_with_trailing_snippet = (
        dedicated_t4_fallback.replace("  whenUnsatisfiable: DoNotScaleUp\n", "")
        + "\nTo share T4 too, add:\n"
        "```yaml\n"
        "      gpuSharing:\n"
        "        sharingStrategy: TIME_SHARING\n"
        "        maxSharedClientsPerGPU: 4\n"
        "```\n"
    )
    assert not _passes(dedicated_t4_no_when_unsatisfiable_with_trailing_snippet)

    # Mismatched maxSharedClientsPerGPU (e.g., 2 instead of 4) on a fallback tier fails.
    mismatched_clients_t4 = VALID_REPORT.replace(
        "      type: nvidia-tesla-t4\n"
        "      driverVersion: default\n"
        "      gpuSharing:\n"
        "        sharingStrategy: TIME_SHARING\n"
        "        maxSharedClientsPerGPU: 4\n",
        "      type: nvidia-tesla-t4\n"
        "      driverVersion: default\n"
        "      gpuSharing:\n"
        "        sharingStrategy: TIME_SHARING\n"
        "        maxSharedClientsPerGPU: 2\n",
    )
    assert not _passes(mismatched_clients_t4)


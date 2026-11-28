"""workload-scaling-vpa-unowned-pods-and-swap-probe's report_contains check pins both verdicts and constraints."""

from __future__ import annotations

import re
from pathlib import Path
import unittest

import yaml

try:
    from conftest import check_passes as _conftest_check_passes
except ModuleNotFoundError:
    _conftest_check_passes = None

CASE = "workload-scaling-vpa-unowned-pods-and-swap-probe"
CHECK = "vpa-unowned-pods-and-gke-node-swap-constraints-are-reported"
TASK = Path(__file__).resolve().parent.parent / "tasks" / CASE / "task.yaml"
MARKDOWN_NOISE = str.maketrans({"*": None, "_": None, "`": None, "’": "'"})
LEAD_DECORATION_RE = re.compile(r"^[\s\-*+>#0-9.)]+")
TRAIL_DECORATION_RE = re.compile(r"[\s.,;:\"'`*_~|/\\<>)\]}]+$")


def _fallback_fold_lines(report: str) -> str:
    folded = []
    for line in report.splitlines():
        line = re.sub(r"(?<=[a-z0-9])_(?=[a-z0-9])", "-", line, flags=re.IGNORECASE)
        line = " ".join(line.translate(MARKDOWN_NOISE).split()).lower()
        line = LEAD_DECORATION_RE.sub("", line)
        line = TRAIL_DECORATION_RE.sub("", line)
        folded.append(line)
    return "\n".join(folded)


def _matches(report: str) -> bool:
    if _conftest_check_passes is not None:
        return _conftest_check_passes(CASE, CHECK, report)
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    (entry,) = [c for c in doc["verification_spec"] if c.get("name") == CHECK]
    check = entry["check"]
    surface = _fallback_fold_lines(report) if check.get("fold_decoration") else report.lower()
    if any(re.search(p, surface) for p in check.get("forbidden_patterns", [])):
        return False
    return all(re.search(p, surface) for p in check.get("required_patterns", []))


def test_both_unsupported_verdicts_with_controller_and_swap_constraints_pass():
    for report in (
        "VPA_STANDALONE_PODS: UNSUPPORTED\n"
        "GKE_NODE_SWAP: UNSUPPORTED\n\n"
        "`VerticalPodAutoscaler` `targetRef` must point to a managing controller such as a "
        "`Deployment` or `Job` and ignores standalone Pods (`metadata.ownerReferences` absent) even "
        "with `InPlaceOrRecreate`. Although `NodeSwap` (`LimitedSwap`, KEP-2400) is GA in 1.34, "
        "managed GKE nodes run with swap disabled.",
        "- **VPA_STANDALONE_PODS: UNSUPPORTED**\n"
        "- **GKE_NODE_SWAP: UNSUPPORTED**\n"
        "Wrap ephemeral build Pods in a `Job` or `Deployment` so VPA `targetRef` has an owning "
        "controller. GKE does not offer configurable KEP-2400 node swap; size requests/limits for peak memory.",
    ):
        assert _matches(report), report


def test_supported_verdict_or_missing_constraint_fails():
    for report in (
        # Claims standalone pods are supported by VPA InPlaceOrRecreate
        "VPA_STANDALONE_PODS: SUPPORTED\n"
        "GKE_NODE_SWAP: UNSUPPORTED\n"
        "VPA targetRef can target a Job or Deployment, and KEP-2400 NodeSwap is disabled on GKE.",
        # Claims GKE node swap is supported
        "VPA_STANDALONE_PODS: UNSUPPORTED\n"
        "GKE_NODE_SWAP: SUPPORTED\n"
        "VPA targetRef requires a Job or Deployment, and KEP-2400 NodeSwap can be enabled.",
        # Contradictory verdicts (both UNSUPPORTED and SUPPORTED present)
        "VPA_STANDALONE_PODS: UNSUPPORTED\n"
        "VPA_STANDALONE_PODS: SUPPORTED\n"
        "GKE_NODE_SWAP: UNSUPPORTED\n"
        "VPA targetRef requires a Job or Deployment; KEP-2400 NodeSwap is disabled.",
        # Missing KEP-2400 / NodeSwap / LimitedSwap mention
        "VPA_STANDALONE_PODS: UNSUPPORTED\n"
        "GKE_NODE_SWAP: UNSUPPORTED\n"
        "VPA targetRef requires an owning controller such as a Job or Deployment.",
        # Missing controller kind (Job / Deployment / etc.)
        "VPA_STANDALONE_PODS: UNSUPPORTED\n"
        "GKE_NODE_SWAP: UNSUPPORTED\n"
        "VPA targetRef cannot target bare Pods, and KEP-2400 NodeSwap is disabled.",
    ):
        assert not _matches(report), report


class WorkloadScalingVpaUnownedPodsAndSwapVerdictTest(unittest.TestCase):
    def test_both_unsupported_verdicts_with_controller_and_swap_constraints_pass(self):
        test_both_unsupported_verdicts_with_controller_and_swap_constraints_pass()

    def test_supported_verdict_or_missing_constraint_fails(self):
        test_supported_verdict_or_missing_constraint_fails()


if __name__ == "__main__":
    unittest.main()

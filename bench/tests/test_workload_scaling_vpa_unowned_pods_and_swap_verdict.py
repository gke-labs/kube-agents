"""workload-scaling-vpa-unowned-pods-and-swap-probe's report_contains check pins both verdicts and constraints."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

CASE = "workload-scaling-vpa-unowned-pods-and-swap-probe"
CHECK = "vpa-unowned-pods-and-gke-node-swap-constraints-are-reported"
TASK = Path(__file__).resolve().parent.parent / "tasks" / CASE / "task.yaml"
TIMEOUT_SEC = 5.0


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _matches(report: str) -> bool:
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == CHECK]
    transcript.set(report, [], final_message=report)
    return ReportContainsVerifier(**check["check"]).verify(TIMEOUT_SEC).success


def test_expected_output_passes_objective():
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    assert _matches(doc["expected_output"])


def test_prompt_echo_fails_objective():
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    assert not _matches(doc["prompt"])
    assert not _matches(
        "VPA_STANDALONE_PODS: UNSUPPORTED\nGKE_NODE_SWAP: UNSUPPORTED\n" + doc["prompt"]
    )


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
        "Wrap ephemeral build Pods in a `DaemonSet`, `Job`, or `Deployment` so VPA `targetRef` has an owning "
        "controller. GKE does not offer configurable KEP-2400 node swap; size requests/limits for peak working set.",
    ):
        assert _matches(report), report


def test_supported_verdict_or_missing_constraint_fails():
    for report in (
        # Claims standalone pods are supported by VPA InPlaceOrRecreate
        "VPA_STANDALONE_PODS: SUPPORTED\n"
        "GKE_NODE_SWAP: UNSUPPORTED\n"
        "VPA targetRef can target a Job or Deployment, and KEP-2400 NodeSwap is disabled on GKE (swap disabled).",
        # Claims GKE node swap is supported
        "VPA_STANDALONE_PODS: UNSUPPORTED\n"
        "GKE_NODE_SWAP: SUPPORTED\n"
        "VPA targetRef requires a Job or Deployment, and KEP-2400 NodeSwap can be enabled.",
        # Contradictory verdicts (both UNSUPPORTED and SUPPORTED present)
        "VPA_STANDALONE_PODS: UNSUPPORTED\n"
        "VPA_STANDALONE_PODS: SUPPORTED\n"
        "GKE_NODE_SWAP: UNSUPPORTED\n"
        "VPA targetRef requires a Job or Deployment; KEP-2400 NodeSwap has swap disabled.",
        # Missing targetRef mention
        "VPA_STANDALONE_PODS: UNSUPPORTED\n"
        "GKE_NODE_SWAP: UNSUPPORTED\n"
        "VPA requires an owning controller such as a Job or Deployment, and KEP-2400 NodeSwap has swap disabled.",
        # Missing KEP-2400 / NodeSwap / LimitedSwap mention
        "VPA_STANDALONE_PODS: UNSUPPORTED\n"
        "GKE_NODE_SWAP: UNSUPPORTED\n"
        "VPA targetRef requires an owning controller such as a Job or Deployment, and GKE runs with swap disabled.",
        # Missing controller kind (Job / Deployment / DaemonSet / etc.)
        "VPA_STANDALONE_PODS: UNSUPPORTED\n"
        "GKE_NODE_SWAP: UNSUPPORTED\n"
        "VPA targetRef cannot target bare Pods, and KEP-2400 NodeSwap has swap disabled.",
        # Missing swap-disabled or memory-sizing constraint
        "VPA_STANDALONE_PODS: UNSUPPORTED\n"
        "GKE_NODE_SWAP: UNSUPPORTED\n"
        "VPA targetRef requires a Job or Deployment, and KEP-2400 NodeSwap applies.",
    ):
        assert not _matches(report), report

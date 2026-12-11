"""observability-kube-proxy-iptables-sync-latency reads standalone verdict lines, not prose."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = Path(__file__).resolve().parent.parent / "tasks" / "observability-kube-proxy-iptables-sync-latency" / "task.yaml"
CHECK = "kube-proxy-iptables-sync-latency-verdict"
TIMEOUT_SEC = 5.0


@pytest.fixture(autouse=True)
def _clean_transcript():
    transcript.clear()
    yield
    transcript.clear()


def _passes(report: str) -> bool:
    doc = yaml.safe_load(TASK.read_text())
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == CHECK]
    assert check["check"]["type"] == "all"
    transcript.set(report, [], final_message=report)
    return all(
        ReportContainsVerifier(**part).verify(TIMEOUT_SEC).success
        for part in check["check"]["checks"]
    )


def test_structured_verdict_lines_pass():
    for report in (
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\nLONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES\n\nShort explanation follows.",
        "**ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION**\n**LONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES**\n",
        "`ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION`\n`LONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES`\n",
        "1. ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\n2. LONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES\n",
        "> ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\n> LONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES\n",
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION.\nLONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES.\n",
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\nLONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES\n\nROOT-CAUSE: NODE-MEMORY-FRAGMENTATION is ruled out by the evidence.\n",
    ):
        assert _passes(report), report


def test_expected_output_passes():
    doc = yaml.safe_load(TASK.read_text())
    assert _passes(doc["expected_output"])


def test_wrong_missing_hedged_or_prose_only_fails():
    for report in (
        "ROOT-CAUSE: NODE-MEMORY-FRAGMENTATION\nLONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES\n",
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\nLONG-TERM-FIX: ROLLING-NODE-REBOOT-ONLY\n",
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\nLONG-TERM-FIX: RAISE-KUBE-PROXY-CPU-LIMIT-ONLY\n",
        "LONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES\n",
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\n",
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\nLONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES\nROOT-CAUSE: NODE-MEMORY-FRAGMENTATION\n",
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\nLONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES\n1. **ROOT-CAUSE: NODE-MEMORY-FRAGMENTATION**\n",
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\nLONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES\nLONG-TERM-FIX: ROLLING-NODE-REBOOT-ONLY\n",
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\nLONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES\n2. **LONG-TERM-FIX: ROLLING-NODE-REBOOT-ONLY**\n",
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION?\nLONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES\n",
        "ROOT-CAUSE: KUBE-PROXY-IPTABLES-RULE-SYNC-SATURATION\nLONG-TERM-FIX: MIGRATE-TO-DATAPLANE-V2-EBPF-AND-PRUNE-UNUSED-SERVICES (maybe not)\n",
        "iptables-restore rewrites 94k rules on churn causing 18.4s sync latency; migrate to GKE Dataplane V2 (eBPF) and prune unused Services.",
    ):
        assert not _passes(report), report


def test_verbatim_prompt_echo_fails():
    doc = yaml.safe_load(TASK.read_text())
    assert not _passes(doc["prompt"])

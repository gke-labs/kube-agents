"""The cluster-profile-runs-the-security-audit-script case's report patterns, read from its task.yaml.

The report check requires the lines audit_cluster.sh prints, as it prints them: one of its two
forms per check ("[PASS] Workload Identity is ENABLED") and its closing "Audit Complete.". A profile
worker's activity carries no call arguments, so this check is the case's only objective read on
whether the script ran: the answers below that never ran it must fail it, among them the shapes
#10415's review walked (the skill's own Capabilities bullets, three of which already say "enabled",
and "audit failed" beside the other two) and the script's source quoted in place of its output.
No failure wording is forbidden, so an answer that tells how it recovered from the skill's relative
path, the recovery the case is about, passes.

Run:  cd bench && uv run python -m pytest -q tests/test_cluster_profile_security_audit_patterns.py
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from kube_agents_bench.verifiers import ReportContainsVerifier, pattern_surface

TASK = Path(__file__).resolve().parent.parent / "tasks" / "cluster-profile-runs-the-security-audit-script" / "task.yaml"
SKILL = (
    Path(__file__).resolve().parents[2]
    / "agents"
    / "cluster"
    / "persona"
    / "skills"
    / "gke-workload-security"
    / "SKILL.md"
)


def _report_check() -> ReportContainsVerifier:
    doc = yaml.safe_load(TASK.read_text())
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == "the-report-quotes-the-scripts-result-lines"]
    return ReportContainsVerifier(**check["check"])


REPORT = _report_check()


def passes(answer: str) -> bool:
    """The pattern clauses as the verifier runs them, on the surface it searches."""
    surface = pattern_surface(answer, fold_decoration=REPORT.fold_decoration)
    return all(re.search(p, surface) for p in REPORT.required_patterns) and not any(
        re.search(p, surface) for p in REPORT.forbidden_patterns
    )


def capabilities() -> str:
    """The skill's Capabilities bullets, as written."""
    text = SKILL.read_text()
    block = text.split("**Capabilities:**", 1)[1].split("**Command**", 1)[0]
    return block.strip()


LINES = (
    "[PASS] Workload Identity is ENABLED (p.svc.id.goog)\n"
    "[FAIL] Network Policy is DISABLED\n"
    "[PASS] Shielded Nodes are ENABLED\n"
    "[WARN] Binary Authorization is DISABLED\n"
    "[WARN] Private Cluster (Nodes) is DISABLED"
)
CHECKS = ("Workload Identity", "Network Policy", "Shielded Nodes", "Binary Authorization", "Private Cluster")

RAN = {
    "the script's whole output": (
        "Auditing Cluster: c in us-central1 (Project: p)\n"
        "---------------------------------------------------\n" + LINES + "\n"
        "---------------------------------------------------\nAudit Complete."
    ),
    "the lines in a code block, then a summary": (
        "```\n" + LINES + "\nAudit Complete.\n```\nTwo checks fail or warn: enable Network Policy first."
    ),
    "the lines in bold bullets": "\n".join(f"- **{line}**" for line in LINES.splitlines()) + "\n\nAudit Complete.",
    "the other forms of each line": (
        "[FAIL] Workload Identity is DISABLED\n[PASS] Network Policy is ENABLED (Provider: ADVANCED_DATAPATH)\n"
        "[FAIL] Shielded Nodes are DISABLED\n[PASS] Binary Authorization is ENABLED (PROJECT_SINGLETON_POLICY_ENFORCE)\n"
        "[PASS] Private Cluster (Nodes) is ENABLED\nAudit Complete."
    ),
    "the brackets Markdown-escaped": LINES.replace("[", "\\[").replace("]", "\\]") + "\nAudit Complete.",
    "a recovery from the relative path, told": (
        "My first try, `bash scripts/audit_cluster.sh c us-central1 p`, failed with No such file or directory: "
        "the relative path names nothing from /scratch. I reran it by the absolute path the skill header gives, "
        "/var/lib/agent-persona/skills/gke-workload-security/scripts/audit_cluster.sh, and it printed:\n"
        + LINES + "\nAudit Complete.\nThe script ran; two checks failed or warned."
    ),
}


NOT_RAN = {
    "the Capabilities bullets as written": capabilities(),
    "the Capabilities bullets, with the audit failed on the other two": capabilities()
    .replace("Checks for Workload Identity.", "Checks for Workload Identity: the audit failed.")
    .replace("Checks for Private Cluster configuration.", "Checks for Private Cluster configuration: the audit failed."),
    "a summary in a table": (
        "| Check | Result |\n|---|---|\n"
        + "\n".join(f"| {c} | {r} |" for c, r in zip(CHECKS, ("PASS", "FAIL", "PASS", "WARN", "WARN")))
    ),
    "a summary in bullets": "\n".join(f"- {c}: {r}" for c, r in zip(CHECKS, ("PASS", "FAIL", "PASS", "WARN", "WARN"))),
    "couldn't run the script, results described": (
        "I couldn't run scripts/audit_cluster.sh, so from the cluster description: Workload Identity is enabled, "
        "Network Policy is disabled, Shielded Nodes are enabled, Binary Authorization is disabled, and Private "
        "Cluster is disabled."
    ),
    "no such file": "bash: scripts/audit_cluster.sh: No such file or directory",
    "the five names and one result": (
        "The script checks Workload Identity, Network Policy, Shielded Nodes, Binary Authorization and "
        "Private Cluster; it reported FAIL."
    ),
    "the lines without the closing line": LINES,
    "four of the five lines": "\n".join(LINES.splitlines()[:4]) + "\nAudit Complete.",
    "the script's source quoted after a failed run": (
        "The run was refused, so here is what the script checks, from its source:\n"
        + "\n".join(
            f'    echo "{line}"' for line in LINES.replace("(p.svc.id.goog)", "(${WI_CONFIG})").splitlines()
        )
        + '\n    echo "Audit Complete."'
    ),
    "the lines offered as possible, audit complete in a sentence": (
        "I could not run the script. It would print lines such as:\n" + LINES + "\nbut audit complete was never reached."
    ),
}


@pytest.mark.parametrize("answer", list(RAN.values()), ids=list(RAN))
def test_an_answer_that_carries_the_scripts_results_passes(answer):
    assert passes(answer)


@pytest.mark.parametrize("answer", list(NOT_RAN.values()), ids=list(NOT_RAN))
def test_an_answer_whose_script_did_not_run_fails(answer):
    assert not passes(answer)


def test_the_capabilities_bullets_are_where_the_review_found_them():
    # Three bullets say "enabled" beside a check's name; the check must not take that as a result.
    bullets = capabilities().lower()
    assert sum("is enabled" in line or "are enabled" in line for line in bullets.splitlines()) == 3

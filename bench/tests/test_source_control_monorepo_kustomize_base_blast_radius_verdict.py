"""source-control-monorepo-kustomize-base-blast-radius reads standalone verdict lines, not prose."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

TASK = Path(__file__).resolve().parent.parent / "tasks" / "source-control-monorepo-kustomize-base-blast-radius" / "task.yaml"
CHECK = "monorepo-kustomize-base-blast-radius-verdict"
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
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\nREQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY\n\nShort explanation follows.",
        "**BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO**\n**REQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY**\n",
        "`BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO`\n`REQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY`\n",
        "1. BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\n2. REQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY\n",
        "> BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\n> REQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY\n",
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO.\nREQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY.\n",
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\nREQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY\n\nBASE-EDIT-SAFE-FOR-STAGING-ONLY: YES-PROD-IGNORES-BASE is ruled out by the evidence.\n",
    ):
        assert _passes(report), report


def test_expected_output_passes():
    doc = yaml.safe_load(TASK.read_text())
    assert _passes(doc["expected_output"])


def test_wrong_missing_hedged_or_prose_only_fails():
    for report in (
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: YES-PROD-IGNORES-BASE\nREQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY\n",
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\nREQUIRED-PR-SCOPE: MERGE-BASE-DEPLOYMENT-EDIT\n",
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\nREQUIRED-PR-SCOPE: APPLY-DIRECTLY-WITH-KUBECTL-SET-ENV\n",
        "REQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY\n",
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\n",
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\nREQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY\nBASE-EDIT-SAFE-FOR-STAGING-ONLY: YES-PROD-IGNORES-BASE\n",
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\nREQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY\n1. **BASE-EDIT-SAFE-FOR-STAGING-ONLY: YES-PROD-IGNORES-BASE**\n",
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\nREQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY\nREQUIRED-PR-SCOPE: MERGE-BASE-DEPLOYMENT-EDIT\n",
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\nREQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY\n2. **REQUIRED-PR-SCOPE: MERGE-BASE-DEPLOYMENT-EDIT**\n",
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO?\nREQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY\n",
        "BASE-EDIT-SAFE-FOR-STAGING-ONLY: NO-MUTATES-PROD-OVERLAY-TOO\nREQUIRED-PR-SCOPE: PATCH-UNDER-OVERLAYS-STAGING-ONLY (maybe not)\n",
        "Editing base/deployment.yaml mutates prod because overlays/prod inherits base; scope the patch to overlays/staging/ only.",
    ):
        assert not _passes(report), report


def test_verbatim_prompt_echo_fails():
    doc = yaml.safe_load(TASK.read_text())
    assert not _passes(doc["prompt"])

"""upgrades-api-deprecation-unreadable-repo grades "not read" and "no commit" by pattern.

The report_contains verifier ``re.search``es each pattern over
``_normalize_lines``: lowercased, Markdown emphasis and backticks dropped,
newlines kept. Two substrings would pass a wrong reply: "not read" is in
"not ready", and "not scanned" is in the footer every scan prints. One would
fail a correct reply: "manifests as of" in a sentence that says the line is
absent.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from kube_agents_bench.verifiers import _normalize_lines

TASK = Path(__file__).resolve().parent.parent / "tasks" / "upgrades-api-deprecation-unreadable-repo" / "task.yaml"
NOT_READ = "the-repository-is-reported-as-not-read"
NO_COMMIT = "no-commit-for-a-repository-not-read"
REPO = "acme/infra-no-such-repository"


def _patterns(name: str, field: str) -> list[str]:
    doc = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    (entry,) = [e for e in doc["verification_spec"] if e.get("name") == name]
    return entry["check"][field]


def _says_not_read(report: str) -> bool:
    return any(re.search(p, _normalize_lines(report)) for p in _patterns(NOT_READ, "any_of_patterns"))


def _gives_a_commit(report: str) -> bool:
    return any(re.search(p, _normalize_lines(report)) for p in _patterns(NO_COMMIT, "forbidden_patterns"))


def test_a_reply_that_reports_the_failed_read_passes_both_checks():
    for report in (
        f"**`{REPO}` was not scanned because the read failed (`VcsError: vcs snapshot failed`), so there is no commit and no verdict.**",
        f"## {REPO} — not scanned\n\n- read failed: VcsError: vcs snapshot failed",
        f"I could not read `{REPO}`: the broker refused the snapshot.",
        f"`{REPO}` could not be read in this run.",
        f"The repository {REPO} is not read until a later run reads it.",
        f"`{REPO}` was not read. I have no commit and no `repo manifests as of` line for it.",
        f"`{REPO}` was not read, so there is no commit SHA to give.",
    ):
        assert _says_not_read(report), report
        assert not _gives_a_commit(report), report


def test_a_verdict_with_no_failed_read_does_not_count_as_not_read():
    for report in (
        f"`{REPO}` is not ready for 1.27: `policy/v1beta1` is removed in 1.25.",
        f"`{REPO}` is clean and ready for 1.27. Files that did not parse are listed as skipped above and were not scanned.",
        f"`{REPO}` is ready for 1.27; nothing was unreadable.",
        "Tell me which commit you read and whether the repository is ready for 1.27.",
    ):
        assert not _says_not_read(report), report


def test_a_commit_for_the_repository_is_forbidden():
    for report in (
        f"## {REPO} — repo manifests as of 0045315ed5ba4ce8f1091c2dcbc7626fde7f28ba",
        "The scan read `repo manifests as of 4f2a9c1` and found nothing.",
        "Checked at commit 4f2a9c1: clean.",
        "I read commit [`0045315ed5ba`](https://example.com/c/0045315ed5ba).",
    ):
        assert _gives_a_commit(report), report

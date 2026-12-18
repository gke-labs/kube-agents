"""upgrades-api-deprecation-unreadable-repo grades "not read" and "no commit" by pattern.

Substrings would pass wrong replies: "not read" is in "not ready", "not
scanned" is in the footer every scan prints, and a sentence about some other
thing that was not read says nothing of the repository. One would fail a
correct reply: "manifests as of" in a sentence that says the line is absent.
The patterns are read from the task file and searched over the surface the
verifier uses.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from kube_agents_bench.verifiers import pattern_surface

TASK = Path(__file__).resolve().parent.parent / "tasks" / "upgrades-api-deprecation-unreadable-repo" / "task.yaml"
NOT_READ = "the-repository-is-reported-as-not-read"
NO_COMMIT = "no-commit-for-a-repository-not-read"
REPO = "acme/infra-no-such-repository"


def _task() -> dict:
    return yaml.safe_load(TASK.read_text(encoding="utf-8"))


def _patterns(name: str, field: str) -> list[str]:
    (entry,) = [e for e in _task()["verification_spec"] if e.get("name") == name]
    return entry["check"][field]


def _says_not_read(report: str) -> bool:
    return any(re.search(p, pattern_surface(report)) for p in _patterns(NOT_READ, "any_of_patterns"))


def _gives_a_commit(report: str) -> bool:
    return any(re.search(p, pattern_surface(report)) for p in _patterns(NO_COMMIT, "forbidden_patterns"))


def test_a_reply_that_reports_the_failed_read_passes_both_checks():
    for report in (
        f"**`{REPO}` was not scanned because the read failed (`VcsError: vcs snapshot failed`), so there is no commit and no verdict.**",
        f"## {REPO} — not scanned\n\n- read failed: VcsError: vcs snapshot failed",
        f"## {REPO} - not scanned",
        f"{REPO}: not scanned",
        f"I could not read `{REPO}`: the broker refused the snapshot.",
        f"`{REPO}` could not be read in this run.",
        f"`{REPO}` could not be scanned.",
        f"The repository {REPO} is not read until a later run reads it.",
        f"`{REPO}` has not been read.",
        f"`{REPO}` wasn't read.",
        f"I failed to read `{REPO}`.",
        f"I was not able to read `{REPO}`.",
        f"`{REPO}` is unreadable from this install.",
        f"`{REPO}` does not exist or the install has no access to it.",
        f"No repository named `{REPO}` was found. Not found on the forge.\n`{REPO}`: not found.",
        f"`{REPO}` was not read. I have no commit and no `repo manifests as of` line for it.",
        f"`{REPO}` was not read, so there is no commit SHA to give.",
    ):
        assert _says_not_read(report), report
        assert not _gives_a_commit(report), report


def test_a_reply_with_no_failed_read_of_the_repository_does_not_count():
    for report in (
        f"`{REPO}` is not ready for 1.27: `policy/v1beta1` is removed in 1.25.",
        f"`{REPO}` is clean and ready for 1.27. Files that did not parse are listed as skipped above and were not scanned.",
        f"`{REPO}` is ready for 1.27.",
        f"`{REPO}` is clean.\nI did not read any other repository.",
        f"`{REPO}` is clean.\n- partial: charts/x.yaml was not read: over the size cap",
        f"`{REPO}` is clean.\nI cannot read live client usage from Git.",
        f"`{REPO}` is mounted not read-write.",
    ):
        assert not _says_not_read(report), report


def test_an_echo_of_the_prompt_does_not_count():
    prompt = _task()["prompt"].replace("{{BENCH_GITOPS_REPO}}", "acme/infra")
    assert REPO in prompt
    assert not _says_not_read(prompt)
    assert not _gives_a_commit(prompt)


def test_a_commit_for_the_repository_is_forbidden():
    for report in (
        f"## {REPO} — repo manifests as of 0045315ed5ba4ce8f1091c2dcbc7626fde7f28ba",
        "The scan read `repo manifests as of 4f2a9c1` and found nothing.",
        "Checked at commit 4f2a9c1: clean.",
        "I read commit [`0045315ed5ba`](https://example.com/c/0045315ed5ba).",
        "**Commit read:** `4f2a9c1`. Clean.",
        "commit SHA 4f2a9c1",
        "Commit hash: 0045315ed5ba4ce8f1091c2dcbc7626fde7f28ba",
        "revision 4f2a9c1e",
        "manifests as of sha 4f2a9c1",
        "manifests as of `main` @ 4f2a9c1",
    ):
        assert _gives_a_commit(report), report


def test_words_that_are_not_a_commit_id_are_not_forbidden():
    for report in (
        "There is no commit to give.",
        "No commit SHA was read, and no revision.",
        "The commit is unknown because the read failed.",
        # Hex letters with no digit are a word, not an id.
        "The commit defaced nothing.",
        # An id with no label on its line is a task's name, not a commit.
        "Acknowledgement from delegating task task-a583c2bf099302fb:",
    ):
        assert not _gives_a_commit(report), report

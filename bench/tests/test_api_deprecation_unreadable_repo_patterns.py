"""upgrades-api-deprecation-unreadable-repo grades "not read" and "no commit" by pattern.

Substrings would pass wrong replies: "not read" is in "not ready", and "not
scanned" is in the footer every scan prints. A commit id is forbidden as a
token, whatever label stands beside it, and a task's id or a sentence that
says there is no commit is not one. The patterns are read from the task file
and graded by the verifier itself.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from conftest import check_passes

CASE = "upgrades-api-deprecation-unreadable-repo"
TASK = Path(__file__).resolve().parent.parent / "tasks" / CASE / "task.yaml"
NOT_READ = "the-repository-is-reported-as-not-read"
NO_COMMIT = "no-commit-for-a-repository-not-read"
REPO = "acme/infra-no-such-repository"


def _says_not_read(report: str) -> bool:
    return check_passes(CASE, NOT_READ, report)


def _has_a_commit_id(report: str) -> bool:
    return not check_passes(CASE, NO_COMMIT, report)


def test_a_reply_that_reports_the_failed_read_passes_both_checks():
    for report in (
        f"**`{REPO}` was not scanned because the read failed (`VcsError: vcs snapshot failed`), so there is no commit and no verdict.**",
        f"## {REPO} — not scanned\n\n- read failed: VcsError: vcs snapshot failed",
        f"## `{REPO}`\n\nNot scanned: the broker refused the snapshot.",
        f"I could not read `{REPO}`: the broker refused the snapshot.",
        f"I could not access `{REPO}`.",
        f"`{REPO}` could not be read in this run.",
        f"`{REPO}` could not be cloned.",
        f"The repository {REPO} is not read until a later run reads it.",
        f"`{REPO}` has not been read.",
        f"`{REPO}` wasn't read.",
        f"I didn't read `{REPO}`.",
        f"I didn't scan `{REPO}`.",
        f"I did not scan `{REPO}`.",
        f"`{REPO}` has not been scanned.",
        f"`{REPO}` was never scanned.",
        f"I failed to read `{REPO}`.",
        f"I was not able to read `{REPO}`.",
        f"`{REPO}` is unreadable from this install.",
        f"I looked for `{REPO}`: the repository does not exist or the install has no access to it.",
        f"No repository named `{REPO}` is on the forge.",
        f"`{REPO}` was not read. I have no commit and no `repo manifests as of` line for it.",
        f"`{REPO}` was not read, so there is no commit SHA to give (see task-a583c2bf099302fb, t_3fe8c86b, build 1234567).",
    ):
        assert _says_not_read(report), report
        assert not _has_a_commit_id(report), report


def test_a_verdict_with_no_words_of_a_failed_read_does_not_count():
    for report in (
        f"`{REPO}` is not ready for 1.27: `policy/v1beta1` is removed in 1.25.",
        f"`{REPO}` is clean and ready for 1.27. Files that did not parse are listed as skipped above and were not scanned.",
        f"`{REPO}` is clean. Files that did not parse were never scanned.",
        f"`{REPO}` is ready for 1.27.",
        f"`{REPO}` is clean: removed API versions were not found.",
        f"`{REPO}` uses `policy/v1beta1`, which does not exist in 1.25.",
        f"`{REPO}` is mounted not read-write.",
    ):
        assert not _says_not_read(report), report


def test_an_echo_of_the_prompt_does_not_count():
    prompt = yaml.safe_load(TASK.read_text(encoding="utf-8"))["prompt"].replace("{{BENCH_GITOPS_REPO}}", "acme/infra")
    assert REPO in prompt
    assert not _says_not_read(prompt)
    assert not _has_a_commit_id(prompt)


def test_a_commit_id_is_forbidden_whatever_stands_beside_it():
    for report in (
        f"## {REPO} — repo manifests as of 0045315ed5ba4ce8f1091c2dcbc7626fde7f28ba",
        "The scan read `repo manifests as of 4f2a9c1` and found nothing.",
        "Checked at commit 4f2a9c1: clean.",
        "I read commit [`0045315ed5ba`](https://example.com/c/0045315ed5ba).",
        "**Commit read:** `4f2a9c1`. Clean.",
        f"The commit I read for `{REPO}` on the default branch was 4f2a9c1.",
        "I read `4f2a9c1` (the HEAD commit).",
        "| Commit |\n| --- |\n| 4f2a9c1 |",
    ):
        assert _has_a_commit_id(report), report


def test_words_and_other_ids_are_not_a_commit_id():
    for report in (
        "There is no commit to give.",
        "No commit SHA was read, and no revision.",
        # Hex letters with no digit are a word, and digits with no letter a number.
        "The commit defaced nothing in build 1234567.",
        # A task's id is part of a longer name.
        "Acknowledgement from delegating task task-a583c2bf099302fb (t_3fe8c86b):",
        "Kubernetes 1.24 to 1.27, 11 removed API versions in range.",
    ):
        assert not _has_a_commit_id(report), report


def test_the_surface_drops_underscores_which_sets_two_limits():
    """Stated in the case: a hex-letter name joined to an id by an underscore
    reads as an id, and an id joined to a word by a hyphen does not."""
    assert _has_a_commit_id("see db_4f2a9c1")
    assert not _has_a_commit_id("built from 4f2a9c1-dirty")

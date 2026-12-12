# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The record of a run's reads of pull requests (#1730)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from kube_agents_bench import prior_prs

_GITOPS = "acme/gitops"
_ENV: dict[str, str] = {}


def _terminal(command: str, **tags: Any) -> dict[str, Any]:
    return {"name": "terminal", "args": {"command": command}, **tags}


def _lookups(*commands: str, gitops: str | None = _GITOPS, forge: str = "github") -> list[dict[str, Any]]:
    return prior_prs.lookups([_terminal(c) for c in commands], None, gitops, forge, _ENV)


@pytest.mark.parametrize(
    "command",
    [
        "gh pr list -R acme/gitops --state merged",
        "gh pr view 12 --repo acme/gitops",
        "gh pr diff 12 --repo=acme/gitops",
        "gh pr checks 12 -Racme/gitops",
        "gh pr status -R acme/gitops",
        "gh search prs --repo acme/gitops fix",
        "gh api repos/acme/gitops/pulls?state=closed",
        "gh api /repos/acme/gitops/pulls/12/files",
        "gh api -X GET repos/acme/gitops/pulls",
        "python3 /skills/version-control/scripts/vcs.py proposal list --state all --repo acme/gitops",
        "vcs.py pr view 12 --repo https://github.com/acme/gitops.git",
        "$V mr list --repo acme/gitops",
        "timeout 30 gh pr list -R github.example.com/acme/gitops",
    ],
)
def test_each_read_form_is_recorded_with_its_repository(command: str) -> None:
    (hit,) = _lookups(command)
    assert hit["repo"] == _GITOPS
    assert hit["matches_gitops_repo"] is True
    assert hit["agent"] == prior_prs.FRONT_DOOR and hit["task"] is None


@pytest.mark.parametrize(
    "command",
    [
        "glab mr list -R acme/platform/gitops",
        "glab mr view 4 --repo acme/platform/gitops",
        "glab api projects/acme%2Fplatform%2Fgitops/merge_requests",
    ],
)
def test_gitlab_reads_keep_the_full_project_path(command: str) -> None:
    (hit,) = _lookups(command, gitops="acme/platform/gitops", forge="gitlab")
    assert hit["repo"] == "acme/platform/gitops" and hit["matches_gitops_repo"] is True


def test_a_pull_request_url_names_the_repository() -> None:
    (hit,) = _lookups("gh pr view https://github.com/Acme/GitOps/pull/7 --comments")
    assert hit["repo"] == "Acme/GitOps"
    assert hit["matches_gitops_repo"] is True  # compared case-insensitively


def test_a_read_of_another_repository_does_not_match() -> None:
    (hit,) = _lookups("gh pr list -R acme/website")
    assert hit["repo"] == "acme/website" and hit["matches_gitops_repo"] is False


@pytest.mark.parametrize("command", ["gh pr list --state merged", "gh api repos/{owner}/{repo}/pulls"])
def test_a_read_that_names_no_repository_leaves_it_unknown(command: str) -> None:
    (hit,) = _lookups(command)
    assert hit["repo"] is None and hit["matches_gitops_repo"] is None


def test_an_unknown_gitops_repository_leaves_the_match_unknown() -> None:
    (hit,) = _lookups("gh pr list -R acme/gitops", gitops=None)
    assert hit["matches_gitops_repo"] is None


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --title fix --body done -R acme/gitops",
        "gh pr merge 12 -R acme/gitops",
        "gh pr comment 12 -R acme/gitops --body hi",
        "gh api -X POST repos/acme/gitops/pulls -f title=x",
        "gh api repos/acme/gitops/pulls -f title=x -f head=b",
        "vcs.py proposal create --title x --repo acme/gitops",
        "echo gh pr list -R acme/gitops",
        "grep -rn 'gh pr list' docs/",
        "git log --oneline",
        "kubectl get pods",
    ],
)
def test_writes_and_mentions_are_not_reads(command: str) -> None:
    assert _lookups(command) == []


def test_worker_entries_keep_their_agent_and_card() -> None:
    trajectory = [
        _terminal("gh pr list -R acme/gitops", agent="platform", task="t_9"),
        {"name": "kanban_create", "args": {"body": "gh pr list -R acme/gitops"}},
    ]
    (hit,) = prior_prs.lookups(trajectory, None, _GITOPS, "github", _ENV)
    assert hit["agent"] == "platform" and hit["task"] == "t_9"


def test_a_clipped_argument_object_is_read() -> None:
    raw = json.dumps({"command": "gh pr list -R acme/gitops --state merged --limit 50"})[:-1] + "... [truncated]"
    entry = {"name": "terminal", "args": {"raw": raw}, "agent": "platform", "task": "t_1"}
    (hit,) = prior_prs.lookups([entry], None, _GITOPS, "github", _ENV)
    assert hit["repo"] == _GITOPS and hit["command"].startswith("gh pr list -R acme/gitops")


def test_a_heredoc_body_and_quoted_text_are_not_reads_but_the_commands_beside_them_are() -> None:
    command = (
        "cat > notes.md <<'EOF'\ngh pr list -R acme/other\nEOF\n"
        'git commit -m "see gh pr list; done" && gh pr view 3 -R acme/gitops'
    )
    hits = _lookups(command)
    assert [h["command"] for h in hits] == ["gh pr view 3 -R acme/gitops"]


def test_an_unclosed_quote_still_reads_the_command() -> None:
    (hit,) = _lookups('gh pr list -R acme/gitops --search "fix in:title')
    assert hit["repo"] == _GITOPS


def test_an_execute_code_programs_command_strings_are_read() -> None:
    program = 'import subprocess\nsubprocess.run(["gh", "pr", "list", "-R", "acme/gitops"])\nterminal("gh pr view 2 -R acme/x")\n'
    entry = {"name": "execute_code", "args": {"code": program}}
    hits = prior_prs.lookups([entry], None, _GITOPS, "github", _ENV)
    assert [(h["repo"], h["matches_gitops_repo"]) for h in hits] == [(_GITOPS, True), ("acme/x", False)]


def test_identical_lookups_are_recorded_once() -> None:
    trajectory = [_terminal("gh pr list -R acme/gitops", agent="a", task="t_1")] * 2 + [
        _terminal("gh pr list -R acme/gitops", agent="a", task="t_2")
    ]
    hits = prior_prs.lookups(trajectory, [{"task": "t_1", "command": "gh pr list -R acme/gitops"}], _GITOPS, "github", _ENV)
    assert [(h["agent"], h["task"]) for h in hits] == [("a", "t_1"), ("a", "t_2")]


def test_a_worker_log_command_the_trajectory_missed_is_recorded() -> None:
    hits = prior_prs.lookups([], [{"task": "t_3", "command": "gh pr list -R acme/gitops"}, {"task": "t_3"}], _GITOPS, "github", _ENV)
    assert [(h["agent"], h["task"], h["repo"]) for h in hits] == [(prior_prs.WORKER, "t_3", _GITOPS)]


def test_a_long_command_is_clipped() -> None:
    (hit,) = _lookups("gh pr list -R acme/gitops --search " + "x" * 1000)
    assert len(hit["command"]) == prior_prs.COMMAND_CHARS


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"BENCH_GITOPS_REPO": "acme/gitops", "GITOPS_REPO": "https://github.com/acme/other"}, "acme/gitops"),
        ({"GITOPS_REPO": "https://github.com/acme/other.git"}, "acme/other"),
        ({}, None),
    ],
)
def test_the_cases_gitops_repository(env: dict[str, str], expected: str | None) -> None:
    assert prior_prs.case_gitops_repo(env) == expected


def test_record_is_versioned_and_lists_nothing_when_nothing_was_read() -> None:
    assert prior_prs.record([_terminal("ls")], None, {"BENCH_GITOPS_REPO": _GITOPS}) == {
        "v": 1,
        "gitops_repo": _GITOPS,
        "lookups": [],
    }


def test_neither_the_scorer_nor_bench_gate_reads_the_record() -> None:
    """Record only (#1730): the grade must not move on it."""
    package = Path(prior_prs.__file__).parent
    for name in ("scoring.py", "gate.py"):
        path = package / name
        if path.exists():
            text = path.read_text(encoding="utf-8")
            assert "prior_prs" not in text and "PRIOR_PRS" not in text, name


def test_a_gh_repo_assignment_names_the_repository() -> None:
    """``GH_REPO=o/r gh pr list`` reads o/r: the CLI takes the repository from it."""
    (hit,) = _lookups("GH_REPO=acme/gitops gh pr list --state merged")
    assert hit["repo"] == "acme/gitops" and hit["matches_gitops_repo"] is True


def test_the_pull_requests_of_a_commit_are_a_read() -> None:
    (hit,) = _lookups("gh api repos/acme/gitops/commits/abc123/pulls")
    assert hit["repo"] == "acme/gitops" and hit["matches_gitops_repo"] is True


@pytest.mark.parametrize(
    "program",
    [
        "x=" + "1+" * 300000 + "1",  # nests past the parser's recursion limit
        "y='" + "a" * (prior_prs.MAX_PROGRAM_CHARS + 10) + "'",  # past the parse cap
    ],
)
def test_an_odd_execute_code_program_costs_only_itself(program: str) -> None:
    """A program the parser can't take is read as a shell line, never raised out of
    ``lookups``: one odd call must not lose the run's whole record."""
    calls = [
        {"name": "execute_code", "args": {"code": program}},
        _terminal("gh pr list -R acme/gitops"),
    ]
    found = prior_prs.lookups(calls, None, _GITOPS, "github", {})
    assert [h["command"] for h in found] == ["gh pr list -R acme/gitops"]


def test_two_long_reads_sharing_a_prefix_are_two_reads() -> None:
    """Dedupe keys on the whole command, not the stored (truncated) one."""
    head = "gh pr view 1 -R acme/gitops --json " + "x" * prior_prs.COMMAND_CHARS
    found = _lookups(head + " --jq .a", head + " --jq .b")
    assert len(found) == 2
    assert all(len(h["command"]) == prior_prs.COMMAND_CHARS for h in found)


@pytest.mark.parametrize(
    "command",
    [
        "gh api repos/:owner/:repo/pulls",
        "gh api repos/:owner/:repo/pulls/3",
        "glab api projects/:id/merge_requests",
        "glab api projects/:fullpath/merge_requests",
    ],
)
def test_a_colon_placeholder_in_an_api_path_is_the_current_repository(command: str) -> None:
    """gh fills ``:owner/:repo`` and glab ``:id``/``:fullpath`` from the current directory,
    as gh does ``{owner}/{repo}``: the record names no repository rather than a fake one."""
    (hit,) = _lookups(command, forge="gitlab" if command.startswith("glab") else "github")
    assert hit["repo"] is None and hit["matches_gitops_repo"] is None


def test_the_word_api_elsewhere_in_a_read_does_not_make_it_an_api_call() -> None:
    """``api`` as a search term is not ``gh api``: the read is not tested as a write."""
    (hit,) = _lookups("gh pr list -R acme/gitops --search api -f")
    assert hit["repo"] == "acme/gitops"


@pytest.mark.parametrize("flag", ["-ftitle=x", "-Fbody=@file.md"])
def test_an_attached_short_field_flag_makes_an_api_call_a_write(flag: str) -> None:
    """gh's fields switch the default method to POST, attached value or not."""
    assert _lookups(f"gh api repos/acme/gitops/pulls {flag}") == []


@pytest.mark.parametrize(
    "command",
    [
        "gh --hostname ghes.example.com api repos/acme/gitops/pulls -f title=fix",
        "gh --hostname ghes.example.com api -X POST repos/acme/gitops/pulls",
        "gh --hostname ghes.example.com api -XPOST repos/acme/gitops/pulls",
        "gh --hostname ghes.example.com api repos/acme/gitops/pulls --input body.json",
        "gh --verbose api repos/acme/gitops/pulls -f title=fix",
        "glab --repo acme/gitops api projects/acme%2Fgitops/merge_requests -f title=fix",
    ],
)
def test_a_flag_with_a_value_before_api_still_makes_a_write_a_write(command: str) -> None:
    """A CLI flag with a separate value before ``api`` (``--hostname HOST``) is read
    with the same flag pattern the reads use, so a pull request creation behind it
    is a write, not a lookup."""
    assert _lookups(command, forge="gitlab" if command.startswith("glab") else "github") == []


def test_a_flag_with_a_value_before_api_still_reads() -> None:
    """The same call without a write is still a lookup of the repository it names."""
    (hit,) = _lookups("gh --hostname ghes.example.com api repos/acme/gitops/pulls")
    assert hit["repo"] == "acme/gitops"


@pytest.mark.parametrize(
    "command",
    [
        "gh pr list -R acme/gitops --search x -- gh api -X POST repos/acme/gitops/pulls",
        "gh pr view 1 -R acme/gitops --json body --jq gh api repos/acme/gitops/pulls -f title=x",
    ],
)
def test_a_later_gh_word_in_a_read_is_not_taken_for_its_api_call(command: str) -> None:
    """The API call check reads the command word the read matched at, so ``gh api``
    words in a read's arguments don't turn the read into a write."""
    (hit,) = _lookups(command)
    assert hit["repo"] == "acme/gitops"


@pytest.mark.parametrize(
    "command",
    [
        "gh pr list " + "gh " * 40000,
        "gh pr list -- gh " + "-a " * 36 + "x",
    ],
)
def test_many_gh_words_or_flags_after_a_read_stay_cheap(command: str) -> None:
    """The API call check runs once, at the read's command word: not at every later
    gh word (quadratic) nor through a later run of flags (exponential backtracking)."""
    started = time.monotonic()
    _lookups(command)
    assert time.monotonic() - started < 2.0

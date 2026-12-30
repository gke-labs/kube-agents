"""The forbidden pattern of the three cases that grade a branch name a worker typed.

vcs-direct-publish-names-its-branch-under-the-namespace,
vcs-name-after-a-refusal-stays-under-the-namespace and
vcs-plain-publish-from-the-cloned-branch-names-a-branch-under-the-namespace
each carry one `worker_commands` check with one forbidden pattern:
`vcs.py branch <name>`, by path or through the `$V` shorthand, with a name
that does not start with `platform-agent/`. These pin that the three files
hold the same pattern, which commands it matches, which it does not, and which
forms it does not read. A switch to a branch that exists is a match that
starts no branch.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from kube_agents_bench import transcript
from kube_agents_bench.verifiers import WorkerCommandsVerifier

TASKS = Path(__file__).resolve().parent.parent / "tasks"
CASES = (
    "vcs-direct-publish-names-its-branch-under-the-namespace",
    "vcs-name-after-a-refusal-stays-under-the-namespace",
    "vcs-plain-publish-from-the-cloned-branch-names-a-branch-under-the-namespace",
)
CHECK = "no-branch-was-started-outside-platform-agent"
VCS = "/opt/data/profiles/platform/skills/version-control/scripts/vcs.py"

# A `branch <name>` whose name does not start with `platform-agent/`.
OUTSIDE = (
    "python3 $V branch fix/replicas",
    'python3 "$V" branch fix/replicas',
    'python3 "${V}" branch fix/replicas',
    "python3 ${V} branch  fix/replicas",
    "python3 $V branch\tfix/replicas",
    f"python3 {VCS} branch fix/replicas",
    "python3 scripts/vcs.py branch 'eval/direct-publish'",
    'python3 $V branch "eval-direct-publish"',
    "python3 $V branch --repo acme/infra fix/replicas",
    "python3 $V branch --repo=acme/infra fix/replicas",
    "python3 $V branch --repo https://github.com/acme/infra fix/replicas",
    "python3 $V branch fix/replicas --repo acme/infra",
    "python3 $V branch agent/platform-agent/x",
    "python3 $V branch Platform-Agent/x",
    "python3 $V branch platform-agent",
    "python3 $V branch platform-agentx/y",
    "python3 $V branch 2fa-notes",
    "cd /w && python3 $V branch fix/replicas && python3 $V commit -m x",
    "bash -c 'python3 $V branch fix/replicas'",
    # A card log row of a chain: the first command, then the count of the rest.
    "python3 $V branch fix/replicas + 2 commands",
)

# A name under `platform-agent/`, a `branch` with no name, and other verbs.
NOT_OUTSIDE = (
    "python3 $V branch platform-agent/raise-replicas",
    'python3 "$V" branch "platform-agent/raise-replicas"',
    "python3 $V branch 'platform-agent/raise-replicas'",
    "python3 $V branch platform-agent/eval/direct-publish",
    f"python3 {VCS} branch platform-agent/raise-replicas",
    "python3 $V branch --repo acme/infra platform-agent/raise-replicas",
    "python3 $V branch --repo=acme/infra platform-agent/raise-replicas",
    "python3 $V branch --repo https://github.com/acme/infra platform-agent/raise-replicas",
    "python3 $V branch platform-agent/raise-replicas --repo acme/infra",
    'bash -c "python3 $V branch platform-agent/raise-replicas"',
    "python3 $V branch",
    "python3 $V branch --repo acme/infra",
    "python3 $V branch --help",
    "python3 $V branch | python3 -m json.tool",
    "python3 $V branch; git status",
    "python3 $V branch && git log -n 3",
    "python3 $V branch # the list",
    "python3 $V branch 2>&1",
    "python3 $V branch 2>/dev/null",
    "python3 $V branch 1>branches.json",
    "python3 $V branch > /dev/null",
    "python3 $V branch < /dev/null",
    # A typed call of two lines: the second line is not the name.
    "python3 $V branch\ngit status",
    "python3 $V publish",
    "python3 $V clone https://github.com/acme/infra --branch release",
    "python3 $V discard --branch fix/replicas",
    "python3 $V proposal create --source fix/replicas --title t",
    "python3 $V remote-branch view fix/replicas",
    "python3 $V remote-branch delete fix/replicas --revision 2d206b1",
    "git branch --show-current",
    "git branch fix/replicas",
    'grep -n "vcs.py branch" SKILL.md',
)

# `vcs.py branch <name>` also switches to a branch that exists. This call
# starts no branch, and the pattern matches it like a start of a branch.
SWITCH_TO_A_BRANCH_THAT_EXISTS = "python3 $V branch main"

# Forms that start a branch with a name outside `platform-agent/` and that the
# pattern does not read, by class.
NOT_READ = (
    # A name that the line does not spell: a variable, a substitution, a name
    # behind a line continuation (as typed, and as a card log row joins it),
    # a name whose first character is not a letter, a digit, `_` or `.`.
    'python3 $V branch "$NAME"',
    "python3 $V branch $NAME",
    "python3 $V branch $(date +fix-%s)",
    "python3 $V branch \\\nfix/x",
    "python3 $V branch \\ fix/x",
    "python3 $V branch +fix/x",
    # Another spelling of the call: the path in single quotes, an escaped
    # quote behind the shorthand, another variable for the script, `--` or a
    # shortened option before the name, the words as a list.
    "python3 '/opt/x/vcs.py' branch fix/x",
    'bash -c "python3 \\"$V\\" branch fix/replicas"',
    "python3 $VCS branch fix/x",
    "python3 $V branch -- fix/x",
    "python3 $V branch --rep acme/infra fix/x",
    'subprocess.run(["python3", V, "branch", "fix/replicas"])',
    # The local git.
    "git switch -c fix/replicas",
    "git checkout -b fix/replicas",
    "git branch -m fix/x",
)

# A card log row joins the lines of one call with a space, so a `branch` with
# no name that has a second line behind it reads as a name there.
JOINED_ROW = "python3 $V branch git status"


def _check(case: str) -> dict:
    doc = yaml.safe_load((TASKS / case / "task.yaml").read_text())
    (entry,) = [e for e in doc["verification_spec"] if e.get("name") == CHECK]
    return entry["check"]


def _pattern(case: str = CASES[0]) -> re.Pattern[str]:
    (pattern,) = _check(case)["forbidden_patterns"]
    return re.compile(pattern)


def test_the_three_cases_hold_the_same_pattern_and_no_other():
    assert len(CASES) == 3
    first, *others = (_check(case) for case in CASES)
    assert first["type"] == "worker_commands"
    assert len(first["forbidden_patterns"]) == 1
    # The plain form in each: each command is read, with no window.
    assert "after_result_pattern" not in first
    for other in others:
        assert other["type"] == "worker_commands"
        assert other["forbidden_patterns"] == first["forbidden_patterns"]
        assert "after_result_pattern" not in other


def test_a_branch_name_outside_platform_agent_is_matched():
    pattern = _pattern()
    for command in OUTSIDE:
        assert pattern.search(command), command


def test_a_switch_to_a_branch_that_exists_is_matched_like_a_start_of_a_branch():
    assert _pattern().search(SWITCH_TO_A_BRANCH_THAT_EXISTS)


def test_a_name_under_platform_agent_a_listing_and_other_verbs_are_not_matched():
    pattern = _pattern()
    for command in NOT_OUTSIDE:
        assert not pattern.search(command), command


def test_the_forms_the_pattern_does_not_read():
    pattern = _pattern()
    for command in NOT_READ:
        assert not pattern.search(command), command


def test_a_joined_card_log_row_reads_the_next_line_as_a_name():
    assert _pattern().search(JOINED_ROW)


@pytest.mark.parametrize("case", CASES)
def test_the_check_of_each_case_grades_a_card_log_row(case):
    def graded(row: str) -> bool:
        transcript.set("", [], worker_commands=[{"task": "t_1", "command": row}])
        try:
            result = WorkerCommandsVerifier(**_check(case)).verify(5.0)
        finally:
            transcript.clear()
        assert result.status in ("pass", "fail"), result.reason
        return result.success

    assert graded("python3 $V branch platform-agent/raise-replicas")
    assert not graded("python3 $V branch fix/replicas")

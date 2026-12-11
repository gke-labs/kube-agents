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

"""Where a run looked up pull requests, so a run that read an earlier run's is visible (#1730).

The case's GitOps repository is shared across runs, and the pull requests an
earlier repetition opened and merged stay listable there: a run that lists or
opens them can copy the earlier run's fix instead of finding its own. This
module records each read of pull requests (GitLab: merge requests) the run's
calls made, which repository it named, and whether that is the case's GitOps
repository. Recorded, never scored: the harness writes it to its own sidecar
file (``KUBE_AGENTS_PRIOR_PRS_FILE``), and neither the scorer nor bench-gate
reads it.

A read is one argv of a ``terminal`` command, or of a string an
``execute_code`` program carries, whose command word
(:func:`kube_agents_bench.github_writes.runs_command`) spells one of
:data:`READ_COMMANDS`. Writes are ``github_writes``' and are not matched here.
The repository is the one ``-R``/``--repo`` names, else the one an API path
names, else the one a pull request URL in the argv names; ``None`` when
nothing does (the current directory's repository): a leading ``GH_REPO=`` or
``GITLAB_REPO=`` assignment counts as naming it, as the CLIs read it.

Not matched: reads by ``curl``/``wget`` against a forge's API, ``gh api graphql``
queries, ``gh api search/issues`` with ``is:pr``, and an MCP forge tool's calls.
A record that misses them understates, never misattributes.
"""

from __future__ import annotations

import ast
import os
import re
import shlex
import urllib.parse
from collections.abc import Iterable, Mapping
from typing import Any

from kube_agents_bench import forges, github_writes, gitops
from kube_agents_bench.shell_words import ShellReadLimitError

#: The sidecar's schema version.
VERSION = 1
#: Who made a call that carries no ``agent`` tag: the front door's own turn.
FRONT_DOOR = "front-door"
#: Who ran a command from the workers' card logs (``worker_commands``), which
#: name the card but not the profile.
WORKER = "worker"
#: How much of a command the record keeps.
COMMAND_CHARS = 300
#: A forge CLI's flags before its subcommand, each with an optional value.
_CLI_FLAGS = r"(?: -\S+(?: \S+)?)*"
#: The commands that read pull requests or merge requests, matched against an
#: argv's command word's basename and the words after it joined by spaces, as
#: ``github_writes.WRITING_COMMANDS`` are.
READ_COMMANDS = tuple(
    re.compile(p + r"(?!\S)")
    for p in (
        rf"gh{_CLI_FLAGS} pr (?:list|view|diff|checks|status)",
        rf"gh{_CLI_FLAGS} search prs",
        rf"gh{_CLI_FLAGS} api(?: \S+)*? /?repos/[^/\s]+/[^/\s?]+/(?:commits/[^/\s]+/)?pulls(?:[/?]\S*)?",
        rf"glab{_CLI_FLAGS} mr (?:list|view|diff)",
        rf"glab{_CLI_FLAGS} api(?: \S+)*? /?projects/[^/\s]+/merge_requests(?:[/?]\S*)?",
        rf"(?:{github_writes.VCS_SCRIPT}) (?:proposal|pr|mr) (?:list|view|commits)",
    )
)
#: The flags that name the repository a read is about.
_REPO_FLAGS = ("-R", "--repo")
#: The environment variables gh and glab read the repository from, as a leading
#: ``NAME=value`` word of the argv.
_REPO_ENV = ("GH_REPO=", "GITLAB_REPO=")
#: The longest ``execute_code`` program parsed for its strings: past it the
#: program is read as a shell line, so one huge call can't stall the record.
MAX_PROGRAM_CHARS = 256 * 1024
#: ``gh api``'s flags that make the call a write: a method other than GET, or
#: fields, which turn the default method to POST.
_API_METHOD_FLAGS = ("-X", "--method")
_API_FIELD_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input")
_API_PATHS = (
    re.compile(r"^/?repos/([^/\s]+/[^/\s?]+)/(?:commits/[^/\s]+/)?pulls(?:[/?]|$)"),
    re.compile(r"^/?projects/([^/\s]+)/merge_requests(?:[/?]|$)"),
)
_CODE_TOOL = "execute_code"
_PLACEHOLDER = "{"


def _reads_at(argv: list[str], index: int) -> bool:
    joined = " ".join([os.path.basename(argv[index]), *argv[index + 1 :]])
    return any(p.match(joined) for p in READ_COMMANDS)


def _api_writes(argv: list[str]) -> bool:
    """Whether a ``gh api``/``glab api`` argv is a write by its method or fields."""
    method = None
    fields = False
    for at, word in enumerate(argv):
        for flag in _API_METHOD_FLAGS:
            if word == flag and at + 1 < len(argv):
                method = argv[at + 1]
            elif word.startswith(flag + "=") or (flag == "-X" and word.startswith("-X") and len(word) > 2):
                method = word.split("=", 1)[1] if "=" in word else word[2:]
        if (
            word in _API_FIELD_FLAGS
            or any(word.startswith(f + "=") for f in _API_FIELD_FLAGS if f.startswith("--"))
            # A short field flag with its value attached: -fkey=value, -Fkey=value.
            or (word[:2] in ("-f", "-F") and len(word) > 2 and not word.startswith("--"))
        ):
            fields = True
    if method is not None:
        return method.upper() != "GET"
    return fields


#: ``gh api``/``glab api``: ``api`` as the subcommand after the CLI and its
#: flags, by the same flag pattern the reads use, so ``gh --hostname HOST api``
#: is an API call and ``gh pr list --search api`` is not. Matched only at the
#: command word a read matched at.
_API_CALL = re.compile(rf"(?:gh|glab){_CLI_FLAGS} api(?!\S)")


def _reads(argv: list[str]) -> bool:
    # The command word the read matched at, so the API call check reads that
    # one word, where READ_COMMANDS' own pattern already ran: not a later
    # gh/glab word in the same argv, and not every one of them.
    matched: list[int] = []

    def reads_at(words: list[str], index: int) -> bool:
        if _reads_at(words, index):
            matched.append(index)
            return True
        return False

    if not github_writes.runs_command(argv, reads_at):
        return False
    at = matched[-1]
    if _API_CALL.match(" ".join([os.path.basename(argv[at]), *argv[at + 1 :]])):
        return not _api_writes(argv[at + 1 :])
    return True


def _normalize(repo: str, forge: str) -> str:
    """``owner/name`` from what a flag names: a URL or ``HOST/OWNER/REPO`` loses its host."""
    slug = repo.strip()
    if "://" in slug:
        slug = urllib.parse.urlsplit(slug).path
    elif slug.startswith("git@") and ":" in slug:
        slug = slug.split(":", 1)[1]
    slug = slug.strip("/")
    slug = slug.removesuffix(".git")
    if "/-/" in slug:
        slug = slug.split("/-/", 1)[0]
    parts = slug.split("/")
    if forge != forges.FORGE_GITLAB and len(parts) > 2:
        parts = parts[-2:]
    return "/".join(parts)


def _repo_of(argv: list[str], forge: str, environ: Mapping[str, str]) -> str | None:
    for at, word in enumerate(argv):
        for flag in _REPO_FLAGS:
            if word == flag and at + 1 < len(argv):
                return _normalize(argv[at + 1], forge)
            if word.startswith(flag + "="):
                return _normalize(word.split("=", 1)[1], forge)
        if word.startswith("-R") and len(word) > 2 and not word.startswith("--"):
            return _normalize(word[2:], forge)
    for word in argv:
        for name in _REPO_ENV:
            if word.startswith(name) and len(word) > len(name):
                return _normalize(word[len(name) :], forge)
    for word in argv:
        for pattern in _API_PATHS:
            match = pattern.match(word)
            if match:
                # gh fills ``{owner}/{repo}`` in from the current directory's repository.
                named = urllib.parse.unquote(match.group(1))
                # ``{owner}``, or the colon form (``:owner/:repo``, glab's ``:id``).
                placeholder = _PLACEHOLDER in named or any(part.startswith(":") for part in named.split("/"))
                return None if placeholder else named
    try:
        refs = forges.proposal_refs(" ".join(argv), forge, environ)
    except ValueError:
        refs = []
    return refs[0][0] if refs else None


def _code_strings(program: str) -> list[str]:
    """The command lines an ``execute_code`` program may hand a shell: each
    string literal, and each list or tuple of string literals as one argv.
    A program that does not parse (clipped) is read as a shell line itself."""
    if len(program) > MAX_PROGRAM_CHARS:
        return [program[:MAX_PROGRAM_CHARS]]
    try:
        tree = ast.parse(program)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        # Clipped, or nested past the parser's limits: one odd call must not
        # cost the run its whole record.
        return [program]
    lines: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            lines.append(node.value)
        elif isinstance(node, (ast.List, ast.Tuple)) and node.elts and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts
        ):
            lines.append(shlex.join(e.value for e in node.elts))  # type: ignore[union-attr]
    return lines


def _segments(text: str) -> list[list[str]]:
    try:
        return github_writes.command_argvs(text)
    except ShellReadLimitError:
        return []


def _hits(text: str, forge: str, environ: Mapping[str, str]) -> Iterable[tuple[str, str | None]]:
    for argv in _segments(text):
        if argv and _reads(argv):
            yield " ".join(argv), _repo_of(argv, forge, environ)


def case_gitops_repo(environ: Mapping[str, str] | None = None) -> str | None:
    """The case's GitOps repository: ``BENCH_GITOPS_REPO``, else ``GITOPS_REPO``'s slug."""
    env = os.environ if environ is None else environ
    named = (env.get(github_writes.GITOPS_REPO_ENV_VAR) or "").strip()
    if named:
        return named
    return gitops.repo_slug(env.get("GITOPS_REPO") or "") or None


def case_forge(environ: Mapping[str, str] | None = None) -> str:
    """``BENCH_FORGE``, ``github`` unset; read without :func:`forges.forge_name`'s
    checks, which a record has no use for."""
    env = os.environ if environ is None else environ
    return (env.get(forges.FORGE_ENV_VAR) or forges.FORGE_GITHUB).strip().lower()


def lookups(
    trajectory: list[Any] | None,
    worker_commands: list[Any] | None,
    gitops_repo: str | None,
    forge: str,
    environ: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Each read of pull requests the run's calls made, once per agent, card and command.

    ``trajectory`` is the run's (the front door's calls and the workers',
    tagged ``agent`` and ``task``); ``worker_commands`` is the workers'
    terminal commands from their card logs (``result.metadata``), whose read
    adds nothing a trajectory entry of the same card already recorded.
    """
    from kube_agents_bench.verifiers import _CODE_TOOLS, _code_call_text  # lazy: verifiers is heavy

    env = os.environ if environ is None else environ
    found: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any, str]] = set()

    def add(agent: str, task: Any, command: str, repo: str | None) -> None:
        key = (agent, task, command)
        if key in seen:
            return
        seen.add(key)
        if repo is None or gitops_repo is None:
            matches = None
        else:
            matches = repo.lower() == gitops_repo.lower()
        found.append(
            {"agent": agent, "task": task, "command": command[:COMMAND_CHARS], "repo": repo, "matches_gitops_repo": matches}
        )

    for entry in trajectory or []:
        if not isinstance(entry, dict) or entry.get("name") not in _CODE_TOOLS:
            continue
        text = _code_call_text(entry)
        if not text:
            continue
        lines = _code_strings(text) if entry.get("name") == _CODE_TOOL else [text]
        for line in lines:
            for command, repo in _hits(line, forge, env):
                add(entry.get("agent") or FRONT_DOOR, entry.get("task"), command, repo)
    traced = {(task, command) for _, task, command in seen}
    for row in worker_commands or []:
        if not isinstance(row, dict) or not isinstance(row.get("command"), str):
            continue
        for command, repo in _hits(row["command"], forge, env):
            if (row.get("task"), command) not in traced:
                add(WORKER, row.get("task"), command, repo)
    return found


def record(
    trajectory: list[Any] | None,
    worker_commands: list[Any] | None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """The sidecar's payload: ``{"v", "gitops_repo", "lookups"}``, lookups empty when none were seen."""
    repo = case_gitops_repo(environ)
    return {
        "v": VERSION,
        "gitops_repo": repo,
        "lookups": lookups(trajectory, worker_commands, repo, case_forge(environ), environ),
    }

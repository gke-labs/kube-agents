"""The worker image is Ubuntu 26.04 LTS with the worker's user, and carries no Node.

a2a/Dockerfile.worker used to build its final stage on the node image and later
on Debian 13. Nothing in the worker runs Node: the worker adapter and the
core-agent harness are Go binaries, and each MCP server the harness starts is
the worker adapter itself. The node image was there for its `node` user (UID
and GID 1000, home /home/node), which the session spawner and the operator's
profile worker pods rely on, and it brought npm, whose bundled modules were
every Node package finding in a scan of the image. The final stage is now the
Ubuntu 26.04 LTS base images.json pins, removes Ubuntu's stock UID/GID 1000
`ubuntu` user, and creates the `node` user itself.

These tests hold five things about the final stage, read as instructions and
shell commands, so a comment or a quoted string can neither fail nor satisfy
them:

- its base is images.json's `ubuntu` entry, not a node image;
- no command it runs is Node or a JavaScript package manager, no package it
  installs is one, and nothing it copies in is one. A sentence that mentions
  npm in a file the stage writes (a license notice, say) is not a command;
- it removes Ubuntu's stock `ubuntu` user, creates group and user `node` with
  id 1000 and home /home/node, runs as that user, and sets HOME to that
  directory;
- its apt layer runs `apt-get upgrade` between the update and the install;
- a build step makes the broker client's relay session as the worker's user,
  with an endpoint alone, in a RUN that is not before the install of
  python3-requests and that has no `||` to hide a failed step.

Each check also runs against changed copies of the Dockerfile that break it, so
a reader that matches nothing cannot pass.
"""

from __future__ import annotations

import json
import re
import shlex
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_WORKER_DOCKERFILE = _REPO_ROOT / "a2a" / "Dockerfile.worker"
_INVENTORY = _REPO_ROOT / "images.json"
_BASE_ENTRY = "ubuntu"
_STOCK_USER = "ubuntu"
_USERDEL_STOCK = ["userdel", "-r", _STOCK_USER]
_DOCKER_HUB_PREFIXES = ("docker.io/library/", "docker.io/", "library/")
# The Node runtime and the JavaScript package managers, as a command or as the
# last component of a path.
_NODE_PROGRAMS = frozenset(
    {
        "node",
        "nodejs",
        "npm",
        "npx",
        "pnpm",
        "pnpx",
        "yarn",
        "yarnpkg",
        "corepack",
        "bun",
        "bunx",
        "deno",
    }
)
# The Debian packages that install one. A name that starts with `node-` is a
# packaged Node module, which depends on nodejs.
_NODE_PACKAGES = frozenset({"nodejs", "npm", "yarnpkg", "libnode-dev"})
_NODE_PACKAGE_PREFIXES = ("node-", "nodejs-", "libnode")
_NODE_MODULES_DIR = "node_modules"
_NODE_IMAGE_NAME = "node"
_PACKAGE_INSTALLERS = frozenset({"apt-get", "apt", "aptitude"})
_INSTALL_VERB = "install"
_UPDATE = ("apt-get", "update")
_UPGRADE = ("apt-get", "upgrade")
_INSTALL = ("apt-get", "install")
_ASSUME_YES = frozenset({"-y", "--yes", "--assume-yes"})
# What the node image's own Dockerfile ran, and so what the pods expect.
_USER = "node"
_USER_ID = "1000"
_HOME = "/home/node"
_GROUPADD = ["groupadd", "--gid", _USER_ID, _USER]
_USERADD = [
    "useradd",
    "--uid",
    _USER_ID,
    "--gid",
    _USER,
    "--shell",
    "/bin/bash",
    "--create-home",
    _USER,
]
# Shell words after which the next word starts a command.
_SHELL_KEYWORDS = frozenset(
    {
        "if",
        "then",
        "else",
        "elif",
        "do",
        "while",
        "until",
        "!",
        "{",
        "(",
        "time",
        "exec",
    }
)
# Shell words that end a command without starting one a check reads.
_SHELL_CLOSERS = frozenset({"fi", "done", "esac", "}", ")"})
_COMMAND_STRING_FLAG = "-c"
# Programs whose `-c` argument is a shell script of its own.
_SHELLS = frozenset({"sh", "bash", "dash", "su"})
_CONTINUATION = "\\"
_COMMENT = "#"
_SHELL_INSTRUCTIONS = ("RUN",)
_COPY_INSTRUCTIONS = ("COPY", "ADD")
_FLAG_PREFIX = "--"
_FROM_FLAG = "--from="
# The build guard: a loop over program names that asks `command -v` for each and exits 1.
_GUARD_LOOP_RE = re.compile(r"for\s+\w+\s+in\s+([^;]+);\s*do\b")
_GUARD_FAILS_RE = re.compile(r"^.*?command\s+-v\b.*?\bexit\s+1\b.*?\bdone\b", re.DOTALL)
_GUARD_INSTALL_RE = re.compile(r"\bapt-get\b[^&|;]*\binstall\b")
# The build step that makes the broker client's relay session: the call, the
# package the call imports, and the program that runs the call.
_SESSION_CALL = "credential_proxy_client.ApiSession("
_SESSION_PACKAGE = "python3-requests"
_SESSION_PROGRAM_PREFIX = "python3"
_SWITCH_USER = "su"
# After a command, the shell word that lets the commands behind it run when the command failed.
_OR_OPERATOR = "||"
_MOVED = "a2a/Dockerfile.worker no longer spells this line as the changed copies below expect"


def _instructions(dockerfile_text: str) -> list[tuple[str, str]]:
    """The Dockerfile's instructions in order, as (keyword, arguments) pairs.

    Continuation lines are joined with nothing between them, as the builder
    joins them, and comment and blank lines are dropped, inside a continued
    instruction too.
    """
    instructions = []
    pending: list[str] = []
    for raw in dockerfile_text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith(_COMMENT):
            continue
        continued = line.endswith(_CONTINUATION)
        pending.append(line[: -len(_CONTINUATION)] if continued else line)
        if continued:
            continue
        keyword, _, arguments = "".join(pending).strip().partition(" ")
        instructions.append((keyword.upper(), arguments.strip()))
        pending = []
    if pending:
        raise ValueError("the Dockerfile ends inside a continued instruction")
    return instructions


def _arg_defaults(instructions: list[tuple[str, str]]) -> dict[str, str]:
    """The default of every ARG declared before the first FROM."""
    defaults = {}
    for keyword, arguments in instructions:
        if keyword == "FROM":
            break
        if keyword == "ARG" and "=" in arguments:
            name, _, value = arguments.partition("=")
            defaults[name.strip()] = value.strip()
    return defaults


def _expand(text: str, defaults: dict[str, str]) -> str:
    for name, value in defaults.items():
        text = text.replace("${" + name + "}", value).replace("$" + name, value)
    return text


def _stages(
    instructions: list[tuple[str, str]],
) -> list[tuple[str, str, list[tuple[str, str]]]]:
    """Every stage as (base reference with ARG defaults applied, its name or "", its instructions)."""
    defaults = _arg_defaults(instructions)
    stages: list[tuple[str, str, list[tuple[str, str]]]] = []
    for keyword, arguments in instructions:
        if keyword == "FROM":
            words = [
                word for word in arguments.split() if not word.startswith(_FLAG_PREFIX)
            ]
            name = words[2] if len(words) > 2 and words[1].upper() == "AS" else ""
            stages.append((_expand(words[0], defaults), name, []))
        elif stages:
            stages[-1][2].append((keyword, arguments))
    return stages


def _repository(reference: str) -> str:
    """A reference's repository, without its tag and digest and without Docker Hub's prefixes."""
    repository = reference.split("@", 1)[0]
    if ":" in repository.rsplit("/", 1)[-1]:
        repository = repository.rsplit(":", 1)[0]
    for prefix in _DOCKER_HUB_PREFIXES:
        if repository.startswith(prefix):
            return repository[len(prefix) :]
    return repository


def _is_node_image(reference: str) -> bool:
    return _repository(reference).rsplit("/", 1)[-1] == _NODE_IMAGE_NAME


def _commands(script: str) -> list[list[str]]:
    """The commands a shell script runs, each as its words, quotes removed.

    A quoted string is one word, so text inside it is never read as a command,
    except the script handed to a shell's `-c`, which is read as commands too.
    Leading `NAME=value` assignments are dropped.
    """
    lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    # `#` inside a word is not a comment in a Dockerfile RUN, which has no newlines left.
    lexer.commenters = ""
    commands: list[list[str]] = []
    current: list[str] = []

    def end() -> None:
        nonlocal current
        while current and "=" in current[0] and not current[0].startswith("="):
            current = current[1:]
        if current:
            commands.append(current)
            for index, word in enumerate(current[:-1]):
                if word == _COMMAND_STRING_FLAG and Path(current[0]).name in _SHELLS:
                    commands.extend(_commands(current[index + 1]))
        current = []

    for token in lexer:
        if (
            token
            and all(char in lexer.punctuation_chars for char in token)
            and token not in ("(", ")")
        ):
            if set(token) & set("<>"):
                # A redirection: its target is the next word, which stays in the command.
                continue
            end()
        elif not current and token in _SHELL_KEYWORDS | _SHELL_CLOSERS:
            continue
        elif token in ("(", ")"):
            end()
        else:
            current.append(token)
    end()
    return commands


def _stage_commands(stage: list[tuple[str, str]]) -> list[list[list[str]]]:
    """The commands of each RUN instruction of a stage, one list per RUN."""
    return [
        _commands(arguments)
        for keyword, arguments in stage
        if keyword in _SHELL_INSTRUCTIONS
    ]


def _names_node_program(path: str) -> bool:
    parts = Path(path).parts
    return bool(parts) and (parts[-1] in _NODE_PROGRAMS or _NODE_MODULES_DIR in parts)


def _base_problems(dockerfile_text: str, inventory: dict) -> list[str]:
    """What is wrong with the final stage's base; empty when it is the inventory's Ubuntu pin."""
    entry = next(image for image in inventory["images"] if image["name"] == _BASE_ENTRY)
    want = f"{_repository(entry['repository'])}:{entry['tag']}"
    stages = _stages(_instructions(dockerfile_text))
    base = stages[-1][0]
    by_name = {name: reference for reference, name, _ in stages if name}
    # A final stage built on an earlier stage is built on that stage's base.
    seen = set()
    while base in by_name and base not in seen:
        seen.add(base)
        base = by_name[base]
    problems = []
    if _is_node_image(base):
        problems.append(f"the final stage is built on a node image: {base}")
    got = f"{_repository(base)}:{base.split(':', 1)[1] if ':' in base else ''}"
    if got != want:
        problems.append(
            f"the final stage's base is {base}, not images.json's {_BASE_ENTRY} entry ({want})"
        )
    return problems


def _node_problems(dockerfile_text: str) -> list[str]:
    """Every way the final stage runs, installs or copies in Node or a package manager."""
    stages = _stages(_instructions(dockerfile_text))
    node_stages = {
        name for reference, name, _ in stages if name and _is_node_image(reference)
    }
    problems = []
    for keyword, arguments in stages[-1][2]:
        if keyword in _SHELL_INSTRUCTIONS:
            for command in _commands(arguments):
                program = Path(command[0]).name
                if program in _NODE_PROGRAMS:
                    problems.append(f"runs {program}: {' '.join(command)}")
                if program in _PACKAGE_INSTALLERS and _INSTALL_VERB in command:
                    for package in command[command.index(_INSTALL_VERB) + 1 :]:
                        name = package.split("=", 1)[0].split(":", 1)[0]
                        if name in _NODE_PACKAGES or name.startswith(
                            _NODE_PACKAGE_PREFIXES
                        ):
                            problems.append(f"installs the package {name}")
        elif keyword in _COPY_INSTRUCTIONS:
            words = arguments.split()
            source = next(
                (
                    word[len(_FROM_FLAG) :]
                    for word in words
                    if word.startswith(_FROM_FLAG)
                ),
                "",
            )
            if source and (source in node_stages or _is_node_image(source)):
                problems.append(f"copies from a node image: {keyword} {arguments}")
            for path in (word for word in words if not word.startswith(_FLAG_PREFIX)):
                if _names_node_program(path):
                    problems.append(f"copies in {path}: {keyword} {arguments}")
    return problems


def _user_problems(dockerfile_text: str) -> list[str]:
    """What is wrong with the worker's user in the final stage; empty when nothing is."""
    stage = _stages(_instructions(dockerfile_text))[-1][2]
    commands = [command for run in _stage_commands(stage) for command in run]
    problems = []
    if _USERDEL_STOCK not in commands:
        problems.append(f"no `{' '.join(_USERDEL_STOCK)}`")
    elif _GROUPADD in commands and commands.index(_USERDEL_STOCK) > commands.index(
        _GROUPADD
    ):
        problems.append(
            f"`{' '.join(_USERDEL_STOCK)}` runs after `{' '.join(_GROUPADD)}`"
        )
    if _GROUPADD not in commands:
        problems.append(f"no `{' '.join(_GROUPADD)}`")
    if _USERADD not in commands:
        problems.append(f"no `{' '.join(_USERADD)}`")
    for command in commands:
        if (
            command[0] in ("usermod", "userdel", "groupmod", "groupdel")
            and _USER in command[1:]
        ):
            problems.append(f"changes the user after creating it: {' '.join(command)}")
    users = [arguments for keyword, arguments in stage if keyword == "USER"]
    if users[-1:] != [_USER]:
        problems.append(f"the stage's last USER is {users[-1:]}, not {_USER}")
    homes = [
        word.split("=", 1)[1]
        for keyword, arguments in stage
        if keyword == "ENV"
        for word in shlex.split(arguments)
        if word.startswith("HOME=")
    ]
    if homes[-1:] != [_HOME]:
        problems.append(f"the stage's HOME is {homes[-1:]}, not {_HOME}")
    return problems


def _upgrade_problems(dockerfile_text: str) -> list[str]:
    """What is wrong with the final stage's apt layer; empty when it upgrades before it installs."""
    stage = _stages(_instructions(dockerfile_text))[-1][2]
    installing = [
        run
        for run in _stage_commands(stage)
        if any(tuple(command[:2]) == _INSTALL for command in run)
    ]
    if not installing:
        return ["the final stage has no RUN that installs packages with apt-get"]
    problems = []
    for run in installing:
        verbs = [tuple(command[:2]) for command in run]
        if _UPDATE not in verbs or _UPGRADE not in verbs:
            problems.append("an apt-get install RUN does not update and upgrade first")
            continue
        if not verbs.index(_UPDATE) < verbs.index(_UPGRADE) < verbs.index(_INSTALL):
            problems.append(
                "an apt-get install RUN does not run update, upgrade and install in that order"
            )
        upgrade = run[verbs.index(_UPGRADE)]
        if not _ASSUME_YES & set(upgrade):
            problems.append(
                "the apt-get upgrade would wait for an answer: it has no -y"
            )
    return problems


def _guard_problems(dockerfile_text: str) -> list[str]:
    """What is wrong with the build guard; empty when one RUN, after the last package install,
    stops the build for every Node program found on PATH.

    The other checks read what the Dockerfile says. The guard is the one check on what the built
    image holds, so it catches a runtime that an apt dependency or a spelling those checks do not
    read brings in.
    """
    stage = _stages(_instructions(dockerfile_text))[-1][2]
    runs = [
        arguments.replace(_CONTINUATION + "\n", " ")
        for keyword, arguments in stage
        if keyword in _SHELL_INSTRUCTIONS
    ]
    installs = [
        index for index, run in enumerate(runs) if _GUARD_INSTALL_RE.search(run)
    ]
    guards = [
        (index, set(match.group(1).split()))
        for index, run in enumerate(runs)
        for match in _GUARD_LOOP_RE.finditer(run)
        if _GUARD_FAILS_RE.search(run[match.end() :])
    ]
    covering = [index for index, programs in guards if programs >= _NODE_PROGRAMS]
    if not covering:
        missing = (
            sorted(_NODE_PROGRAMS - set().union(*(programs for _, programs in guards)))
            if guards
            else sorted(_NODE_PROGRAMS)
        )
        return [f"no RUN stops the build when one of these is on PATH: {missing}"]
    if installs and max(covering) < max(installs):
        return [
            "the guard runs before the last apt-get install, which may bring Node in as a dependency"
        ]
    return []


def _relay_session_problems(dockerfile_text: str) -> list[str]:
    """What is wrong with the build step for the broker client's relay session; empty when a
    RUN, not before the install of the package, makes the session as the worker's user with an
    endpoint alone, and no `||` in that RUN can hide a failed step.

    The session imports `requests` only when it gets no session of its own, and the worker runs
    as its own user, so each of these is what makes the step fail a build without the package.
    The step is as the worker's user only when the `su` command's own script holds the call: a
    `su` in front of a call that the shell runs itself does not count. The check reads the
    Dockerfile; only a build shows that the import works.
    """
    stage = _stages(_instructions(dockerfile_text))[-1][2]
    runs = _stage_commands(stage)
    scripts = [
        arguments for keyword, arguments in stage if keyword in _SHELL_INSTRUCTIONS
    ]
    installs = [
        index
        for index, run in enumerate(runs)
        if any(
            tuple(command[:2]) == _INSTALL and _SESSION_PACKAGE in command
            for command in run
        )
    ]
    if not installs:
        return [f"no RUN of the final stage installs {_SESSION_PACKAGE}"]
    steps = []
    for index, run in enumerate(runs):
        for position, command in enumerate(run):
            if (
                Path(command[0]).name.startswith(_SESSION_PROGRAM_PREFIX)
                and _COMMAND_STRING_FLAG in command[:-1]
            ):
                program = command[command.index(_COMMAND_STRING_FLAG) + 1]
                if _SESSION_CALL in program:
                    as_worker = any(
                        other[:2] == [_SWITCH_USER, _USER]
                        and _COMMAND_STRING_FLAG in other[:-1]
                        and _SESSION_CALL
                        in other[other.index(_COMMAND_STRING_FLAG) + 1]
                        for other in run[:position]
                    )
                    steps.append((index, program, as_worker))
    if not steps:
        return ["no RUN of the final stage makes the relay session"]
    problems = []
    for index, program, as_worker in steps:
        arguments = program.split(_SESSION_CALL, 1)[1].split(")", 1)[0]
        if "," in arguments or "=" in arguments:
            problems.append(
                "the step gives the session more than an endpoint, so `requests` is not imported"
            )
        if not as_worker:
            problems.append("the step does not run as the worker's user")
        if index < max(installs):
            problems.append(f"the step runs before the install of {_SESSION_PACKAGE}")
        if _OR_OPERATOR in scripts[index]:
            problems.append(
                f"a `{_OR_OPERATOR}` in the step's RUN can hide a failed step, so the build goes on"
            )
    return problems


class WorkerImageBaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _WORKER_DOCKERFILE.read_text(encoding="utf-8")
        self.inventory = json.loads(_INVENTORY.read_text(encoding="utf-8"))

    def test_the_final_stage_is_the_inventorys_ubuntu_pin(self) -> None:
        self.assertEqual(_base_problems(self.text, self.inventory), [])

    def test_the_final_stage_runs_installs_and_copies_no_node(self) -> None:
        self.assertEqual(_node_problems(self.text), [])

    def test_the_final_stage_creates_the_worker_user(self) -> None:
        self.assertEqual(_user_problems(self.text), [])

    def test_a_guard_after_the_last_install_stops_the_build_for_node(self) -> None:
        self.assertEqual(_guard_problems(self.text), [])

    def test_the_apt_layer_upgrades_before_it_installs(self) -> None:
        self.assertEqual(_upgrade_problems(self.text), [])

    def test_a_build_step_makes_the_relay_session_as_the_worker(self) -> None:
        self.assertEqual(_relay_session_problems(self.text), [])


class ChangedCopiesTest(unittest.TestCase):
    """Each check, against copies of the Dockerfile changed to break it."""

    _FROM = "FROM ${UBUNTU_IMAGE}:${UBUNTU_VERSION}\n"
    _IMAGE_ARG = "ARG UBUNTU_IMAGE=ubuntu\n"
    _VERSION_ARG = "ARG UBUNTU_VERSION=resolute@"
    _USERDEL_LINE = "RUN userdel -r ubuntu \\\n"
    _GROUPADD_LINE = "    && groupadd --gid 1000 node \\\n"
    _USERADD_LINE = (
        "    && useradd --uid 1000 --gid node --shell /bin/bash --create-home node \\\n"
    )
    _UPGRADE_LINE = "    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \\\n"
    _INSTALL_LINE = "    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ca-certificates curl python3 python3-yaml python3-requests jq git \\\n"
    _SESSION_STEP_START = "    && su node -s /bin/sh -c 'python3 -I -B -c \"import sys; sys.path.insert(0, "
    _SESSION_STEP_CALL = 'credential_proxy_client.ApiSession(\\"http://credential-proxy.invalid\\")'
    _SESSION_STEP_AS_WORKER = "su node -s /bin/sh -c"
    _USER_LINE = "USER node\n"
    _HOME_LINE = "ENV HOME=/home/node \\\n"
    _ENTRYPOINT = 'ENTRYPOINT ["/usr/local/bin/worker-adapter"]\n'
    # The line an open change adds to the final stage: prose about npm, in a file.
    _LICENSE_NOTICE = (
        "RUN printf '%s\\n' \\\n"
        '      "Ubuntu packages: /usr/share/doc/<package>/copyright." \\\n'
        '      "npm packages: the license files in each package under /usr/local/lib/node_modules." \\\n'
        "      >> /usr/share/licenses/kube-agents/README\n"
    )

    def setUp(self) -> None:
        self.text = _WORKER_DOCKERFILE.read_text(encoding="utf-8")
        self.inventory = json.loads(_INVENTORY.read_text(encoding="utf-8"))
        # The changes below replace these lines, so each must be there to replace.
        for line in (
            self._FROM,
            self._IMAGE_ARG,
            self._USERDEL_LINE,
            self._GROUPADD_LINE,
            self._USERADD_LINE,
            self._UPGRADE_LINE,
            self._INSTALL_LINE,
            self._USER_LINE,
            self._HOME_LINE,
            self._ENTRYPOINT,
        ):
            self.assertEqual(self.text.count(line), 1, _MOVED)
        self.assertEqual(self.text.count(self._VERSION_ARG), 1, _MOVED)

    def _with(self, added: str) -> str:
        return self.text.replace(self._ENTRYPOINT, added + "\n" + self._ENTRYPOINT)

    def test_another_base_is_a_problem(self) -> None:
        for case, text, expected in (
            (
                "the node image",
                self.text.replace(self._FROM, "FROM node:24-slim\n"),
                "built on a node image",
            ),
            (
                "the node image by ARG default",
                self.text.replace(
                    self._IMAGE_ARG, "ARG UBUNTU_IMAGE=docker.io/library/node\n"
                ),
                "built on a node image",
            ),
            (
                "a node stage",
                self.text.replace(self._FROM, "FROM node:24-slim AS base\nFROM base\n"),
                "built on a node image",
            ),
            (
                "a mirror's node image",
                self.text.replace(self._FROM, "FROM mirror.gcr.io/library/node:24\n"),
                "built on a node image",
            ),
            (
                "another Ubuntu pin",
                self.text.replace(
                    self._VERSION_ARG, "ARG UBUNTU_VERSION=noble@"
                ),
                "not images.json's ubuntu entry",
            ),
            (
                "an unpinned Ubuntu",
                self.text.replace(self._FROM, "FROM ubuntu:resolute\n"),
                "not images.json's ubuntu entry",
            ),
            (
                "another image",
                self.text.replace(self._FROM, "FROM python:3.14-slim\n"),
                "not images.json's ubuntu entry",
            ),
        ):
            with self.subTest(case=case):
                problems = _base_problems(text, self.inventory)
                self.assertTrue(
                    any(expected in problem for problem in problems), problems
                )

    def test_running_installing_or_copying_node_is_a_problem(self) -> None:
        for added, expected in (
            ("RUN npm install -g npm@latest", "runs npm"),
            ("RUN cd /app && npx left-pad", "runs npx"),
            ("RUN corepack enable", "runs corepack"),
            ("RUN /usr/local/bin/node --version", "runs node"),
            ("RUN if true; then yarn install; fi", "runs yarn"),
            ('RUN for x in a b; do pnpm add "$x"; done', "runs pnpm"),
            ("RUN NODE_ENV=production np\\\nm ci", "runs npm"),
            ("RUN su node -s /bin/sh -c 'cd /app && npm ci'", "runs npm"),
            ('RUN sh -c "bun install"', "runs bun"),
            ("RUN true | node -e 1", "runs node"),
            (
                "RUN apt-get update && apt-get install -y nodejs",
                "installs the package nodejs",
            ),
            (
                "RUN apt-get install -y --no-install-recommends curl npm=9.2.0",
                "installs the package npm",
            ),
            ("RUN apt-get install -y node-semver", "installs the package node-semver"),
            ("RUN apt install -y yarnpkg", "installs the package yarnpkg"),
            (
                "COPY --from=node:24-slim /usr/local/bin/node /usr/local/bin/node",
                "copies from a node image",
            ),
            (
                "COPY --from=build /usr/local/bin/pnpm /usr/local/bin/",
                "copies in /usr/local/bin/pnpm",
            ),
            (
                "COPY vendor/node_modules /app/node_modules",
                "copies in /app/node_modules",
            ),
            ("ADD node /usr/local/bin/node", "copies in /usr/local/bin/node"),
        ):
            with self.subTest(added=added):
                problems = _node_problems(self._with(added))
                self.assertTrue(
                    any(expected in problem for problem in problems), problems
                )

    def test_copying_from_a_node_stage_is_a_problem(self) -> None:
        text = self.text.replace(self._FROM, "FROM node:24-slim AS js\n" + self._FROM)
        problems = _node_problems(
            text.replace(
                self._ENTRYPOINT,
                "COPY --from=js /usr/local/lib /usr/local/lib\n" + self._ENTRYPOINT,
            )
        )
        self.assertTrue(
            any("copies from a node image" in problem for problem in problems), problems
        )

    def test_words_that_only_mention_node_are_not_a_problem(self) -> None:
        for added in (
            self._LICENSE_NOTICE.rstrip("\n"),
            "# This image used to run `npm ci`.",
            "RUN echo 'npm is not installed here' > /etc/motd",
            "RUN su node -s /bin/sh -c 'test -r /etc/hostname'",
            "RUN chown -R node:node /scratch",
            'RUN for program in node npm npx; do if command -v "${program}"; then exit 1; fi; done',
            "COPY docs/node-pools.md /usr/share/doc/kube-agents/node-pools.md",
            "RUN apt-get install -y --no-install-recommends nodeinfo-tools",
        ):
            with self.subTest(added=added):
                self.assertEqual(_node_problems(self._with(added)), [])

    def test_a_missing_or_different_user_is_a_problem(self) -> None:
        for case, text, expected in (
            (
                "no stock user removal",
                self.text.replace(self._USERDEL_LINE, "RUN true \\\n"),
                "no `userdel -r ubuntu`",
            ),
            (
                "stock user removed after groupadd",
                self.text.replace(
                    self._USERDEL_LINE + self._GROUPADD_LINE,
                    "RUN groupadd --gid 1000 node \\\n    && userdel -r ubuntu \\\n",
                ),
                "runs after `groupadd",
            ),
            (
                "no group",
                self.text.replace(self._GROUPADD_LINE, ""),
                "no `groupadd",
            ),
            ("no user", self.text.replace(self._USERADD_LINE, ""), "no `useradd"),
            (
                "another uid",
                self.text.replace("useradd --uid 1000", "useradd --uid 1001"),
                "no `useradd",
            ),
            (
                "another gid",
                self.text.replace("groupadd --gid 1000", "groupadd --gid 999"),
                "no `groupadd",
            ),
            (
                "another name",
                self.text.replace(
                    self._USERADD_LINE,
                    self._USERADD_LINE.replace(
                        "--create-home node", "--create-home worker"
                    ),
                ),
                "no `useradd",
            ),
            (
                "no home",
                self.text.replace(" --create-home node", " node"),
                "no `useradd",
            ),
            (
                "only said in a string",
                self.text.replace(
                    self._USERADD_LINE,
                    "    && echo 'useradd --uid 1000 --gid node --shell /bin/bash --create-home node' \\\n",
                ),
                "no `useradd",
            ),
            (
                "changed afterwards",
                self._with("RUN usermod --uid 2000 node"),
                "changes the user after creating it",
            ),
            (
                "runs as root",
                self.text.replace(self._USER_LINE, "USER root\n"),
                "the stage's last USER is ['root']",
            ),
            (
                "runs as the base's user",
                self.text.replace(self._USER_LINE, ""),
                "the stage's last USER is []",
            ),
            ("a later USER", self._with("USER 0"), "the stage's last USER is ['0']"),
            (
                "another HOME",
                self.text.replace(self._HOME_LINE, "ENV HOME=/root \\\n"),
                "the stage's HOME is ['/root']",
            ),
        ):
            with self.subTest(case=case):
                self.assertNotEqual(text, self.text, _MOVED)
                problems = _user_problems(text)
                self.assertTrue(
                    any(expected in problem for problem in problems), problems
                )

    def test_an_apt_layer_without_the_upgrade_is_a_problem(self) -> None:
        after_install = self.text.replace(self._UPGRADE_LINE, "").replace(
            self._INSTALL_LINE, self._INSTALL_LINE + self._UPGRADE_LINE
        )
        for case, text, expected in (
            (
                "no upgrade",
                self.text.replace(self._UPGRADE_LINE, ""),
                "does not update and upgrade first",
            ),
            (
                "commented out",
                self.text.replace(
                    self._UPGRADE_LINE,
                    "    # && apt-get upgrade -y --no-install-recommends \\\n",
                ),
                "does not update and upgrade first",
            ),
            (
                "only echoed",
                self.text.replace(
                    self._UPGRADE_LINE, "    && echo 'apt-get upgrade -y' \\\n"
                ),
                "does not update and upgrade first",
            ),
            ("after the install", after_install, "in that order"),
            (
                "no -y",
                self.text.replace(
                    self._UPGRADE_LINE,
                    "    && DEBIAN_FRONTEND=noninteractive apt-get upgrade --no-install-recommends \\\n",
                ),
                "has no -y",
            ),
            (
                "a second install RUN without it",
                self._with("RUN apt-get update && apt-get install -y tini"),
                "does not update and upgrade first",
            ),
        ):
            with self.subTest(case=case):
                self.assertNotEqual(text, self.text, _MOVED)
                problems = _upgrade_problems(text)
                self.assertTrue(
                    any(expected in problem for problem in problems), problems
                )

    def test_a_missing_short_or_early_guard_is_a_problem(self) -> None:
        guard = re.search(
            r"^RUN for program in node [^\n]*\n(?:.*\\\n)*.*\n", self.text, re.MULTILINE
        )
        self.assertIsNotNone(guard, _MOVED)
        block = guard.group(0)
        without = self.text.replace(block, "")
        first_from = self.text.rindex("\nFROM ")
        after_from = self.text.index("\n", first_from + 1) + 1
        changed = {
            "removed": without,
            "one program dropped": self.text.replace(" bunx deno; do", " bunx; do"),
            "does not stop the build": self.text.replace(
                block, block.replace("exit 1", "true")
            ),
            "before the apt layer": without[:after_from] + block + without[after_from:],
        }
        for name, text in changed.items():
            with self.subTest(change=name):
                self.assertNotEqual(text, self.text, _MOVED)
                self.assertNotEqual(_guard_problems(text), [])

    def test_a_missing_or_changed_relay_session_step_is_a_problem(self) -> None:
        step = next(
            (
                line + "\n"
                for line in self.text.splitlines()
                if line.startswith(self._SESSION_STEP_START)
            ),
            "",
        )
        self.assertEqual(self.text.count(step), 1, _MOVED)
        self.assertEqual(step.count(self._SESSION_STEP_CALL), 1, _MOVED)
        self.assertEqual(step.count(self._SESSION_STEP_AS_WORKER), 1, _MOVED)
        without = self.text.replace(step, "")
        final_from = without.rindex("\nFROM ")
        after_from = without.index("\n", final_from + 1) + 1
        early = (
            "RUN su node -s /bin/sh -c 'python3 -I -B -c \"import credential_proxy_client; "
            + self._SESSION_STEP_CALL
            + "\"'\n"
        )
        for case, text, expected in (
            (
                "before the install",
                without[:after_from] + early + without[after_from:],
                "before the install",
            ),
            (
                "the worker's user runs another command",
                self.text.replace(
                    step,
                    "    && su node -s /bin/sh -c true \\\n"
                    + step.replace(self._SESSION_STEP_AS_WORKER, "/bin/sh -c"),
                ),
                "as the worker's user",
            ),
            (
                "a failure the shell ignores",
                self.text.replace(
                    step,
                    step.replace(
                        self._SESSION_STEP_CALL + '"',
                        self._SESSION_STEP_CALL + '" || true',
                    ),
                ),
                "can hide a failed step",
            ),
            ("no step", self.text.replace(step, ""), "makes the relay session"),
            (
                "a session argument",
                self.text.replace(
                    step,
                    step.replace(
                        self._SESSION_STEP_CALL,
                        self._SESSION_STEP_CALL[:-1] + ", object())",
                    ),
                ),
                "more than an endpoint",
            ),
            (
                "not the worker's user",
                self.text.replace(
                    step, step.replace(self._SESSION_STEP_AS_WORKER, "/bin/sh -c")
                ),
                "as the worker's user",
            ),
            (
                "no package",
                self.text.replace(" " + _SESSION_PACKAGE + " ", " "),
                f"installs {_SESSION_PACKAGE}",
            ),
        ):
            with self.subTest(case=case):
                self.assertNotEqual(text, self.text, _MOVED)
                problems = _relay_session_problems(text)
                self.assertTrue(
                    any(expected in problem for problem in problems), problems
                )

    def test_no_apt_install_at_all_is_a_problem(self) -> None:
        text = self.text.replace("apt-get install", "apt-get download")
        self.assertEqual(
            _upgrade_problems(text),
            ["the final stage has no RUN that installs packages with apt-get"],
        )


class ShellReaderTest(unittest.TestCase):
    """_commands reads what a RUN runs, not what it mentions."""

    def test_commands_are_split_and_quotes_are_one_word(self) -> None:
        self.assertEqual(
            _commands(
                "A=1 apt-get update && echo 'npm ci; node x' >> /f; if true; then npm ci | tee log; fi"
            ),
            [
                ["apt-get", "update"],
                ["echo", "npm ci; node x", "/f"],
                ["true"],
                ["npm", "ci"],
                ["tee", "log"],
            ],
        )

    def test_a_shell_command_string_is_read_too(self) -> None:
        self.assertEqual(
            _commands("su node -s /bin/sh -c 'cd /app && npm ci'"),
            [
                ["su", "node", "-s", "/bin/sh", "-c", "cd /app && npm ci"],
                ["cd", "/app"],
                ["npm", "ci"],
            ],
        )

    def test_a_loop_list_is_not_a_command(self) -> None:
        commands = _commands(
            'for program in node npm; do if command -v "${program}" >/dev/null 2>&1; then exit 1; fi; done'
        )
        self.assertEqual(
            [command[0] for command in commands], ["for", "command", "exit"]
        )


if __name__ == "__main__":
    unittest.main()

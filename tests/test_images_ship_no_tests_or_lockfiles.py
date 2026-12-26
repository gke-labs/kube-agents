"""The agent and credential-proxy images ship no lockfile and no test.

A scanner of an image reads a lockfile as the installed versions, and the
packages installed beside Hermes' lockfiles are newer. A secret scanner reports
the sample credentials in tests. Nothing in an image reads either kind, so
deploy/docker/Dockerfile leaves both out at the place each would come in (the
comment above its `hermes-cleaned` stage has the reasoning):

- `hermes-pruned`'s copy of the Hermes files excludes them and checks the copy;
- `mcp-remote-builder` removes them from the tree it builds and checks it;
- the root `.dockerignore` keeps this repository's own test modules out of
  the build context, so no `COPY` of a directory brings one in, nor a
  `testdata/` directory. The fixture an eval case reads (`fixtures/`) ships;
- `proxy-tools` removes gsutil's tests in the layer that installs gsutil, and
  then starts gsutil;
- the last `RUN` of `platform` and of `credential-proxy` looks over the
  finished image.

uv still needs Hermes' pyproject.toml during the build, for the release-age
filter in its `[tool.uv]` table. `hermes-upstream-config` keeps a copy, and
`agent-base` runs its install with a mount of that stage as its directory.

These tests read the Dockerfile as instructions, with comments dropped and
continuation lines joined, and `.dockerignore` as Docker reads it. Each check
also runs against a changed copy that breaks it, so a reader that matches
nothing cannot pass.

A check of the Dockerfile holds three things for each `find` that guards a
stage: the `find` is the exact text below (a path added to its prune list hides
a tree from it), the build fails on what it prints, and no instruction writes to
a shipped image after it. A check of the ignore file holds that no pattern
leaves out a path that a file in an image, or an eval case, names.

The limits: the reader of names sees a path written in text. It does not see a
path a script builds from parts. The Dockerfile reader pins the commands it
knows; it does not run the build.
"""

from __future__ import annotations

import posixpath
import re
import subprocess
import tempfile
import typing
import unittest
from collections import defaultdict
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_DOCKERFILE = _REPO / "deploy" / "docker" / "Dockerfile"
_DOCKERIGNORE = _REPO / ".dockerignore"

# What hermes-pruned's tar leaves out of the copy agent-base starts from.
_EXCLUDES = (
    "--exclude=./opt/hermes/pyproject.toml",
    "--exclude=./opt/hermes/uv.lock",
    "--exclude=./opt/hermes/web/package.json",
    "--exclude=package-lock.json",
    "--exclude=pnpm-lock.yaml",
    "--exclude=yarn.lock",
    "--exclude=__tests__",
    "--exclude='*.test.ts'",
    "--exclude='*.test.tsx'",
    "--exclude='*.test.mjs'",
    "--exclude=./opt/hermes/tests-js",
    "--exclude=./opt/hermes/scripts/tests",
    "--exclude='./opt/hermes/optional-skills/*/*/tests'",
    "--exclude='./opt/hermes/plugins/*/tests'",
    "--exclude='./opt/hermes/evals/*/tests'",
    "--exclude='./opt/hermes/evals/*/test_*.py'",
)

# The names a `find` has to ask for to see every lockfile a scanner reads.
_LOCKFILE_NAMES = (
    "uv.lock",
    "package-lock.json",
    ".package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "yarn.lock",
)

# The `find`s whose result fails the build, per stage, each as the exact text
# between `$(find ` and `)"`. `root` is where it starts and `names` is what it
# asks for; both are part of `find`, and the changed copies below take them out
# one at a time.
_GSUTIL = "/usr/lib/google-cloud-sdk/platform/gsutil"
_LOCKFILES = " -o ".join(f"-name {name}" for name in _LOCKFILE_NAMES)
_HERMES_TEST_NAMES = (
    "tests",
    "__tests__",
    "tests-js",
    "'test_*.py'",
    "conftest.py",
    "'*.test.*'",
)
_HERMES_TESTS = (
    "\\( -type d \\( -name tests -o -name __tests__ -o -name tests-js \\)"
    " -o -type f \\( -name 'test_*.py' -o -name conftest.py -o -name '*.test.*' \\) \\)"
)


class Guard(typing.NamedTuple):
    root: str
    names: tuple[str, ...]
    find: str


_GUARDS = {
    "hermes-pruned": (
        Guard("/out", _LOCKFILE_NAMES, f"/out \\( {_LOCKFILES} \\) -print -quit"),
        Guard(
            "/out/opt/hermes",
            _HERMES_TEST_NAMES,
            "/out/opt/hermes \\( -path /out/opt/hermes/.venv"
            " -o -path '/out/opt/hermes/skills/productivity/*/tests' \\) -prune"
            f" -o {_HERMES_TESTS} -print -quit",
        ),
    ),
    "mcp-remote-builder": (
        Guard(
            "/opt/mcp-remote",
            _LOCKFILE_NAMES,
            f"/opt/mcp-remote \\( {_LOCKFILES} \\) -print -quit",
        ),
        Guard(
            "/opt/mcp-remote",
            ("test", "tests", "__tests__", "'*.test.*'"),
            "/opt/mcp-remote -path /opt/mcp-remote/node_modules -prune"
            " -o \\( -type d \\( -name test -o -name tests -o -name __tests__ \\)"
            " -o -type f -name '*.test.*' \\) -print -quit",
        ),
    ),
    "platform": (
        Guard(
            "/ -xdev",
            _LOCKFILE_NAMES,
            f"/ -xdev \\( {_LOCKFILES} -o -path /opt/hermes/pyproject.toml \\)"
            " -print | head -n 5",
        ),
        Guard(
            "/opt",
            _HERMES_TEST_NAMES,
            "/opt \\( -path /opt/hermes/.venv -o -path /opt/mcp-remote/node_modules"
            " -o -path '/opt/hermes/skills/productivity/*/tests' \\) -prune"
            f" -o {_HERMES_TESTS} -print | head -n 5",
        ),
    ),
    "credential-proxy": (
        Guard(
            "/ -xdev",
            _LOCKFILE_NAMES,
            f"/ -xdev \\( {_LOCKFILES} \\) -print | head -n 5",
        ),
        Guard(
            "/opt/defaults",
            ("tests", "__tests__", "'test_*.py'", "conftest.py"),
            "/opt/defaults \\( -type d \\( -name tests -o -name __tests__ \\)"
            " -o -type f \\( -name 'test_*.py' -o -name conftest.py \\) \\)"
            " -print | head -n 5",
        ),
        Guard(
            _GSUTIL,
            (
                "tests",
                "test",
                "testdata",
                "tests_async",
                "system_tests",
                "'test_*.py'",
                "'*_test.py'",
                "conftest.py",
                "'requirements*.txt'",
            ),
            f"{_GSUTIL} \\( -type d \\( -name tests -o -name test -o -name testdata"
            " -o -name tests_async -o -name system_tests \\)"
            " -o -type f \\( -name 'test_*.py' -o -name '*_test.py' -o -name conftest.py"
            " -o -name 'requirements*.txt' \\) \\)"
            " -print | head -n 5",
        ),
    ),
}

# What makes a `find` fail the build. A `find` in `test -z "$(find ...)"` is one
# link of an `&&` chain, or one command under `set -eu`. A `find` whose output
# goes to `leftover` is followed by the test of `leftover` and an `exit 1`, in
# the form of `platform` (commands under `set -eu`) or of `credential-proxy`
# (an `&&` chain).
_FIND = re.compile(r'\$\(find (.*?)\)"')
_TEST_EMPTY = 'test -z "'
_TO_LEFTOVER = 'leftover="'
_ERREXIT = "set -eu; "
_LEFTOVER_FAILS = re.compile(
    r'(?:; test -z "\$\{leftover\}" \|\| \{ echo "[^"]*: \$\{leftover\}" >&2; exit 1; \}; '
    r'| && \{ test -z "\$\{leftover\}" \|\| \{ echo "[^"]*: \$\{leftover\}" >&2; exit 1; \}; \} && )'
)

# The stages whose directory COPYs from the build context reach a shipped image.
_SHIPPED = ("agent-base", "platform", "credential-proxy")

# A file of this repository that is a test, by its own name or by a directory
# above it. `*_test.py` is not one: Hermes' approvals_test.py is a command. A
# `testdata` directory holds the unit tests' input, which no image runs; a
# `fixtures` directory is not one: an eval case has the agent read from it.
_TEST_FILE = re.compile(r"(^|/)(test_[^/]*\.py|conftest\.py)$")
_TEST_DIRECTORY = re.compile(r"(^|/)(tests|__tests__|testdata)/")
# Shared test-only support modules under agents/platform/scripts/ whose names do
# not start with test_. Excluded by .dockerignore and .gcloudignore.
_TEST_SUPPORT_MODULES = (
    "chat_cases",
    "credential_proxy_test_support",
    "no_live_google_auth",
    "no_live_kubectl",
)
_TEST_SUPPORT_FILES = frozenset(
    f"agents/platform/scripts/{module}.py" for module in _TEST_SUPPORT_MODULES
)
_TEST_IMPORT = re.compile(
    r"^\s*(?:from|import)\s+(test_\w+|conftest|"
    + "|".join(_TEST_SUPPORT_MODULES)
    + r")\b",
    re.MULTILINE,
)

# Each .dockerignore line, and a path only that line keeps out.
_IGNORE_LINES = {
    "agents/**/test_*.py\n": "agents/platform/scripts/test_x.py",
    "agents/**/conftest.py\n": "agents/platform/skills/x/scripts/conftest.py",
    "agents/**/tests\n": "agents/platform/skills/x/tests/data.json",
    "agents/**/__tests__\n": "agents/chat/plugins/x/__tests__/x.test.ts",
    "agents/**/testdata\n": "agents/platform/skills/x/scripts/testdata/a.json",
    **{f"{path}\n": path for path in sorted(_TEST_SUPPORT_FILES)},
}

# The pattern that leaves the unit tests' input out, and the fixture an eval
# case has the agent read from the image.
_FIXTURE_PATTERN = "agents/**/testdata"
_FIXTURE = (
    "agents/platform/skills/fleet-audit/scripts/fixtures/dr_region_capacity_gap.json"
)

# Where a name is looked for: the files under agents/ that an image holds, and
# the eval cases, which tell the agent which file to read. A README is for a
# person with a checkout, who has the tests; no agent is pointed at one.
_AGENTS = "agents"
_EVAL_CASES = "bench/tasks"
_EVAL_CASE_FILE = "task.yaml"
_FOR_A_CHECKOUT = ("README.md",)
# An eval case gives the agent its fields. A comment line in one is for the
# person who maintains the case, and names the unit tests that go with it.
_COMMENT_LINE = re.compile(r"^\s*#.*$", re.MULTILINE)
# A path in text: at least one `/`. A first character of `/`, `~`, `$` or `{`
# roots it outside the repository (a path in an image, a variable), so it is
# matched on its last two parts; another path is resolved from the directory
# of the file that names it and from each directory above that.
_PATH_IN_TEXT = re.compile(r"[A-Za-z0-9_.$~{}/-]*/[A-Za-z0-9_.{}/-]+")
_ROOTED_ELSEWHERE = "/~${"
_TAIL_PARTS = 2

# A Dockerfile, by name, and the ignore file BuildKit reads in place of the
# context's .dockerignore when it is beside one.
_DOCKERFILE_NAME = re.compile(r"(Dockerfile(\..+)?|.+\.Dockerfile|Containerfile)$")
_OWN_IGNORE_SUFFIX = ".dockerignore"
_AGENTS_SOURCE = "agents/"
_AGENTS_MOUNT = "--mount=type=bind,source=agents/"
_OTHER_STAGE = "--from="
# The Dockerfiles built from the repository root that copy from agents/.
_ROOT_CONTEXT = (
    "a2a/Dockerfile.worker",
    "deploy/docker/Dockerfile",
    "deploy/sandbox/Dockerfile",
)

_KEPT_PYPROJECT = "/hermes-config/pyproject.toml"
_PYPROJECT_COPY = f"cp /opt/hermes/pyproject.toml {_KEPT_PYPROJECT}"
_PYPROJECT_HAS_TABLE = f"grep -q '^\\[tool\\.uv\\]$' {_KEPT_PYPROJECT}"
_PYPROJECT_MOUNT = (
    "--mount=type=bind,from=hermes-upstream-config,source=/hermes-config,target=/mnt"
)
_UV_INSTALL = "/usr/local/bin/uv pip install"
# The proof that uv takes Hermes' [tool.uv] table from /mnt: the settings uv
# resolves there, and the two that have to be set in them.
_UV_SETTINGS = (
    f'uv_settings="$({_UV_INSTALL} --show-settings --no-cache'
    " --python /opt/hermes/.venv/bin/python --directory /mnt"
    " --override /tmp/python-security-overrides.txt"
    " --excludes /tmp/python-excluded-packages.txt"
    " $(/opt/hermes/.venv/bin/python3 -B /tmp/apply_python_overrides.py unfiltered"
    ' /tmp/python-security-overrides.txt) ddgs)" && '
)
_UV_SETTINGS_HOLD = (
    "{ printf '%s\\n' \"${uv_settings}\" | grep -A1 'exclude_newer: ExcludeNewer {'"
    " | grep -q 'global: Some(' || { echo \"uv did not take Hermes' release-age filter"
    ' from /mnt/pyproject.toml" >&2; exit 1; }; } && ',
    "{ printf '%s\\n' \"${uv_settings}\" | grep -q 'overrides_from_workspace: \\[$'"
    " || { echo \"uv did not take Hermes' dependency overrides"
    ' from /mnt/pyproject.toml" >&2; exit 1; }; } && ',
)
_GSUTIL_STARTS = "gsutil version -l"


def _instructions(text: str) -> list[str]:
    """The Dockerfile's instructions, comments dropped, continuations joined."""
    out: list[str] = []
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#") or (not current and not line):
            continue
        if line.endswith("\\"):
            current += line[:-1] + " "
            continue
        out.append(current + line)
        current = ""
    if current:
        out.append(current)
    return out


def _stages(text: str) -> dict[str, list[str]]:
    stages: dict[str, list[str]] = {}
    name = ""
    for instruction in _instructions(text):
        if re.match(r"FROM\s", instruction, re.IGNORECASE):
            match = re.match(r"FROM\s+.*\s+AS\s+(\S+)$", instruction, re.IGNORECASE)
            name = match.group(1) if match else f"<unnamed {len(stages)}>"
            stages[name] = [instruction]
        elif name:
            stages[name].append(instruction)
    return stages


def _runs(stage: list[str]) -> list[str]:
    return [re.sub(r"\s+", " ", i) for i in stage if i.startswith("RUN")]


def _fails_the_build(run: str, match: re.Match[str]) -> bool:
    """Whether the RUN fails when the `find` of `match` prints a path."""
    before, after = run[: match.start()], run[match.end() :]
    if before.endswith(_TO_LEFTOVER):
        return bool(_LEFTOVER_FAILS.match(after))
    if not before.endswith(_TEST_EMPTY):
        return False
    before = before[: -len(_TEST_EMPTY)]
    if before.endswith("&& ") and (after.startswith(" && ") or not after.strip()):
        return True
    return _ERREXIT in before and before.endswith("; ") and after.startswith("; ")


def _commands(runs: list[str]) -> list[str]:
    """The commands of the RUNs, split where the shell chains them."""
    return [
        command.strip()
        for run in runs
        for command in re.split(r"&&|\|\||;", run.removeprefix("RUN "))
    ]


def dockerfile_problems(text: str) -> list[str]:
    found: list[str] = []
    stages = _stages(text)

    pruned = " ".join(_runs(stages.get("hermes-pruned", []))) + " "
    for exclude in _EXCLUDES:
        if f" {exclude} " not in pruned:
            found.append(f"hermes-pruned's copy has no {exclude}")
    for path in (
        "/out/opt/hermes/pyproject.toml",
        "/out/opt/hermes/uv.lock",
        "/out/opt/hermes/web/package.json",
    ):
        if f"test ! -e {path} " not in pruned:
            found.append(f"hermes-pruned does not check that {path} is absent")
    if '"dependencies" not in d and "devDependencies" not in d' not in pruned:
        found.append("hermes-pruned does not strip dependencies from /out/opt/hermes/ui-tui/package.json")

    for stage, guards in _GUARDS.items():
        runs = _runs(stages.get(stage, []))
        # The guard of a shipped image is its last RUN: an instruction after it
        # could bring back what it looked for.
        candidates = runs[-1:] if stage in _SHIPPED else runs
        for guard in guards:
            matches = [
                (run, match)
                for run in candidates
                for match in _FIND.finditer(run)
                if match.group(1) == guard.find
            ]
            if not matches:
                found.append(f"{stage} has no check that is exactly: find {guard.find}")
            elif not all(_fails_the_build(run, match) for run, match in matches):
                found.append(
                    f"{stage} does not fail the build on what its find from"
                    f" {guard.root} prints"
                )
        if stage in _SHIPPED:
            writers = [
                i for i in stages.get(stage, []) if re.match(r"(RUN|COPY|ADD)\s", i)
            ]
            if (
                not writers
                or not writers[-1].startswith("RUN")
                or re.sub(r"\s+", " ", writers[-1]) != runs[-1]
            ):
                found.append(f"{stage} writes to the image after its last check")

    builder = " ".join(_runs(stages.get("mcp-remote-builder", [])))
    removal = re.search(r"rm -rf ([^&;]*)", builder)
    removed = removal.group(1).split() if removal else []
    for path in (
        "test",
        "package-lock.json",
        "pnpm-lock.yaml",
        "node_modules/.package-lock.json",
    ):
        if path not in removed:
            found.append(f"mcp-remote-builder does not remove {path}")

    kept = [
        command
        for command in _commands(_runs(stages.get("hermes-upstream-config", [])))
        if _KEPT_PYPROJECT in command
    ]
    if _PYPROJECT_COPY not in kept:
        found.append("hermes-upstream-config does not keep Hermes' pyproject.toml")
    elif kept != [_PYPROJECT_COPY, _PYPROJECT_HAS_TABLE]:
        # Anything else that names the file can empty it, and uv then reads no table.
        found.append(
            "hermes-upstream-config does more to the pyproject.toml it keeps than"
            " copy it and check its [tool.uv] table"
        )
    installs = [
        run for run in _runs(stages.get("agent-base", [])) if _UV_INSTALL in run
    ]
    if len(installs) != 1:
        found.append(f"agent-base has {len(installs)} uv installs, not one")
    for run in installs:
        if _PYPROJECT_MOUNT not in run:
            found.append(
                "agent-base's uv install does not mount hermes-upstream-config at /mnt"
            )
        invocations = [part.split("&&", 1)[0] for part in run.split(_UV_INSTALL)[1:]]
        if not invocations or any(
            re.findall(r"--directory[ =]([^\s)]+)", invocation) != ["/mnt"]
            for invocation in invocations
        ):
            found.append(
                "agent-base's uv install does not run from /mnt, where pyproject.toml is"
            )
        proof = (_UV_SETTINGS, *_UV_SETTINGS_HOLD)
        at = [run.find(part) for part in proof]
        installs_at = [
            m.start()
            for m in re.finditer(re.escape(_UV_INSTALL), run)
            if not run.startswith(_UV_SETTINGS, m.start() - len('uv_settings="$('))
        ]
        if (
            -1 in at
            or at != sorted(at)
            or len(installs_at) != 1
            or installs_at[0] > at[0]
        ):
            found.append(
                "agent-base does not prove that uv takes Hermes' [tool.uv] table"
                " from /mnt"
            )

    tools = [
        run
        for run in _runs(stages.get("proxy-tools", []))
        if "google-cloud-cli=" in run
    ]
    if len(tools) != 1:
        found.append(
            f"proxy-tools has {len(tools)} RUNs that install google-cloud-cli, not one"
        )
    for run in tools:
        removals = [
            m.start()
            for m in re.finditer(r'find "\$\{GSUTIL\}" |rm -f "\$\{GSUTIL\}', run)
        ]
        if f"GSUTIL={_GSUTIL} " not in run or not removals:
            found.append(
                "proxy-tools does not remove gsutil's tests in the RUN that installs it"
            )
        for name in ("tests", "test", "tests_async", "system_tests", "testdata"):
            if not any(
                f"-name {name} " in find
                for find in re.findall(r'find "\$\{GSUTIL\}" (.*?)&&', run)
            ):
                found.append(f"proxy-tools does not remove gsutil's {name} directories")
        if 'rm -f "${GSUTIL}/gslib/commands/test.py"' not in run:
            found.append(
                "proxy-tools does not remove the gsutil command that imports gslib.tests"
            )
        if _GSUTIL_STARTS not in run or (
            removals and run.rindex(_GSUTIL_STARTS) < max(removals)
        ):
            found.append("proxy-tools does not start gsutil after the removal")
    return found


# -- .dockerignore, as Docker reads it ---------------------------------------


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    """A .dockerignore pattern as a regex over a path, as moby's matcher builds it."""
    out = ""
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if pattern.startswith("**", i):
            i += 2
            if pattern.startswith("/", i):
                i += 1
                out += "(?:.*/)?"
            else:
                out += ".*"
            continue
        if char == "*":
            out += "[^/]*"
        elif char == "?":
            out += "[^/]"
        else:
            out += re.escape(char)
        i += 1
    return re.compile(out + r"\Z")


def ignore_rules(text: str) -> list[tuple[bool, re.Pattern[str]]]:
    rules = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        keep = line.startswith("!")
        pattern = line[1:] if keep else line
        pattern = pattern.strip().strip("/")
        rules.append((keep, _pattern_regex(pattern)))
    return rules


def ignored(path: str, rules: list[tuple[bool, re.Pattern[str]]]) -> bool:
    """Whether Docker leaves `path` out of the context: the last matching rule
    decides, and a rule that matches a directory above the path matches it."""
    parts = path.split("/")
    prefixes = ["/".join(parts[: n + 1]) for n in range(len(parts))]
    result = False
    for keep, regex in rules:
        if any(regex.match(prefix) for prefix in prefixes):
            result = not keep
    return result


def copied_directories(text: str) -> list[str]:
    """The directories of this repository that a shipped stage copies whole."""
    found: list[str] = []
    stages = _stages(text)
    for stage in _SHIPPED:
        for instruction in stages.get(stage, []):
            if not instruction.startswith("COPY") or "--from=" in instruction:
                continue
            arguments = [a for a in instruction.split()[1:] if not a.startswith("--")]
            for source in arguments[:-1]:
                if (_REPO / source).is_dir() and source.rstrip("/") not in found:
                    found.append(source.rstrip("/"))
    return found


def is_test(path: str) -> bool:
    return bool(
        _TEST_FILE.search(path)
        or _TEST_DIRECTORY.search(path)
        or path in _TEST_SUPPORT_FILES
    )


def _tracked(directories: list[str]) -> list[str]:
    """The files of this repository under `directories`, as git lists them."""
    try:
        listed = subprocess.run(
            ["git", "-C", str(_REPO), "ls-files", "--", *directories],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
    except (OSError, subprocess.CalledProcessError):
        listed = []
    if listed:
        return listed
    # No git here (a source archive): every file under the directories.
    return sorted(
        path.relative_to(_REPO).as_posix()
        for directory in directories
        for path in (_REPO / directory).rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    )


def context_problems(
    dockerfile: str,
    dockerignore: str,
    files: list[str] | None = None,
    root: Path = _REPO,
) -> list[str]:
    """`files` are paths from the repository root; `root` is where their text is."""
    directories = copied_directories(dockerfile)
    if not directories:
        return ["no shipped stage copies a directory; the reader is stale"]
    rules = ignore_rules(dockerignore)
    files = _tracked(directories) if files is None else files
    found = [
        f"a COPY brings a test into an image: {path}"
        for path in files
        if is_test(path) and not ignored(path, rules)
    ]
    for path in files:
        if is_test(path) or not path.endswith(".py"):
            continue
        if ignored(path, rules):
            continue
        source = (
            (root / path).read_text(encoding="utf-8", errors="replace")
            if (root / path).is_file()
            else ""
        )
        for module in _TEST_IMPORT.findall(source):
            found.append(f"{path} ships and imports {module}, which does not")
    return found


def _left_out(files: list[str], rules: list[tuple[bool, re.Pattern[str]]]) -> set[str]:
    """The files the rules leave out, and each directory they leave out whole."""
    out: set[str] = set()
    for path in files:
        if not ignored(path, rules):
            continue
        out.add(path)
        parts = path.split("/")
        for n in range(1, len(parts)):
            directory = "/".join(parts[:n])
            if ignored(directory, rules):
                out.add(directory)
    return out


def _named(
    reader: str, name: str, left_out: set[str], by_tail: dict[str, list[str]]
) -> str:
    """The left-out path that `name`, written in the file `reader`, is; or ""."""
    if name[0] in _ROOTED_ELSEWHERE:
        parts = [part for part in name.split("/") if part]
        matches = by_tail.get("/".join(parts[-_TAIL_PARTS:]), [])
        return matches[0] if len(parts) >= _TAIL_PARTS and matches else ""
    directory = posixpath.dirname(reader)
    while True:
        candidate = posixpath.normpath(posixpath.join(directory, name))
        if candidate in left_out:
            return candidate
        if not directory:
            return ""
        directory = posixpath.dirname(directory)


def readers(files: list[str], left_out: set[str]) -> list[str]:
    """The files that tell an agent, or a script in an image, which path to read."""
    return sorted(
        path
        for path in files
        if path not in left_out and posixpath.basename(path) not in _FOR_A_CHECKOUT
    ) + sorted(
        path
        for path in _tracked([_EVAL_CASES])
        if posixpath.basename(path) == _EVAL_CASE_FILE
    )


def naming_problems(
    dockerignore: str,
    files: list[str] | None = None,
    texts: dict[str, str] | None = None,
) -> list[str]:
    """A file that ships, or an eval case, names a path the ignore file leaves out.

    `files` are the paths under agents/; `texts` is each reader's text by path.
    """
    rules = ignore_rules(dockerignore)
    files = _tracked([_AGENTS]) if files is None else files
    left_out = _left_out(files, rules)
    # A tail a shipped file or directory also ends in does not say which one
    # a rooted name means (testdata/providers/github beside providers/github).
    shipped_tails = {
        "/".join(parts[n - _TAIL_PARTS : n])
        for parts in (path.split("/") for path in files if path not in left_out)
        for n in range(_TAIL_PARTS, len(parts) + 1)
    }
    by_tail: dict[str, list[str]] = defaultdict(list)
    for path in sorted(left_out):
        tail = "/".join(path.split("/")[-_TAIL_PARTS:])
        if tail not in shipped_tails:
            by_tail[tail].append(path)
    if texts is None:
        texts = {
            path: (_REPO / path).read_text(encoding="utf-8", errors="replace")
            for path in readers(files, left_out)
            if (_REPO / path).is_file()
        }
    found: list[str] = []
    for reader in sorted(texts):
        text = texts[reader]
        if posixpath.basename(reader) == _EVAL_CASE_FILE:
            text = _COMMENT_LINE.sub("", text)
        names = {name.rstrip("./") for name in _PATH_IN_TEXT.findall(text)}
        for name in sorted(names - {""}):
            target = _named(reader, name, left_out, by_tail)
            if target:
                found.append(
                    f"{reader} names {name}, and .dockerignore leaves {target}"
                    " out of the images"
                )
    return found


def _from_agents(instruction: str) -> bool:
    """Whether the instruction takes a file of agents/ from the build context."""
    if instruction.startswith("RUN"):
        return _AGENTS_MOUNT in instruction
    if not re.match(r"(COPY|ADD)\s", instruction) or _OTHER_STAGE in instruction:
        return False
    arguments = [a for a in instruction.split()[1:] if not a.startswith("--")]
    return any(source.startswith(_AGENTS_SOURCE) for source in arguments[:-1])


def dockerfiles() -> list[str]:
    return [
        path
        for path in _tracked(["."])
        if _DOCKERFILE_NAME.match(posixpath.basename(path))
        and not path.endswith(_OWN_IGNORE_SUFFIX)
    ]


def own_ignore_file_problems(root: Path, paths: list[str]) -> list[str]:
    """A Dockerfile under `root` that copies from agents/ and has its own ignore file.

    BuildKit reads `<Dockerfile>.dockerignore` in place of the context's
    .dockerignore, so the patterns this file holds would not apply to it.
    """
    found: list[str] = []
    for path in paths:
        if not (root / path).is_file():
            continue
        text = (root / path).read_text(encoding="utf-8", errors="replace")
        if not any(_from_agents(i) for i in _instructions(text)):
            continue
        if (root / (path + _OWN_IGNORE_SUFFIX)).exists():
            found.append(
                f"{path} copies from agents/ and has {path}{_OWN_IGNORE_SUFFIX},"
                " which Docker reads in place of the root .dockerignore"
            )
    return found


class DockerfileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _DOCKERFILE.read_text(encoding="utf-8")

    def _changed(self, old: str, new: str, count: int = 1) -> str:
        changed = self.text.replace(old, new, count)
        self.assertNotEqual(changed, self.text, old)
        return changed

    def test_the_dockerfile_leaves_out_and_checks_both_kinds(self) -> None:
        self.assertEqual([], dockerfile_problems(self.text))

    def test_a_dropped_exclude_is_caught(self) -> None:
        for exclude in _EXCLUDES:
            with self.subTest(exclude=exclude):
                changed = self._changed(f" {exclude} ", " ")
                self.assertIn(
                    f"hermes-pruned's copy has no {exclude}",
                    dockerfile_problems(changed),
                )

    def test_a_name_dropped_from_a_check_is_caught_in_every_stage(self) -> None:
        for stage, guards in _GUARDS.items():
            for guard in guards:
                self.assertEqual(1, self.text.count(guard.find), guard.find)
                for name in guard.names:
                    with self.subTest(stage=stage, root=guard.root, name=name):
                        target = f"-name {name} "
                        self.assertIn(target, guard.find)
                        changed = self._changed(
                            guard.find, guard.find.replace(target, "", 1)
                        )
                        self.assertIn(
                            f"{stage} has no check that is exactly: find {guard.find}",
                            dockerfile_problems(changed),
                        )

    def test_a_tree_hidden_from_a_check_is_caught(self) -> None:
        # A path added to a prune list, a prune given to a check that has none,
        # and a check that starts lower than its root.
        cases = (
            (
                "platform",
                "/opt \\( -path /opt/hermes/.venv -o ",
                "/opt \\( -path /opt/hermes/.venv -o -path '/opt/*' -o ",
            ),
            (
                "hermes-pruned",
                "/out/opt/hermes \\( -path /out/opt/hermes/.venv -o ",
                "/out/opt/hermes \\( -path /out/opt/hermes/.venv -o -path '/out/opt/hermes/plugins' -o ",
            ),
            (
                "mcp-remote-builder",
                "-path /opt/mcp-remote/node_modules -prune",
                "\\( -path /opt/mcp-remote/node_modules -o -path /opt/mcp-remote/src \\) -prune",
            ),
            (
                "credential-proxy",
                'leftover="$(find /opt/defaults \\( -type d',
                'leftover="$(find /opt/defaults -path /opt/defaults/scripts -prune -o \\( -type d',
            ),
            (
                "credential-proxy",
                'leftover="$(find /opt/defaults \\( -type d',
                'leftover="$(find /opt/defaults/hooks \\( -type d',
            ),
            (
                "platform",
                "-o -path /opt/hermes/pyproject.toml \\) -print | head -n 5",
                "-o -path /opt/hermes/pyproject.toml \\) -maxdepth 1 -print | head -n 5",
            ),
        )
        for stage, old, new in cases:
            with self.subTest(stage=stage, new=new):
                self.assertEqual(1, self.text.count(old), old)
                found = dockerfile_problems(self._changed(old, new))
                self.assertTrue(
                    any(
                        f.startswith(f"{stage} has no check that is exactly: find ")
                        for f in found
                    ),
                    found,
                )

    def test_a_check_whose_result_is_not_used_is_caught(self) -> None:
        lockfile = 'test -z "${leftover}" || { echo "a lockfile is in the image: ${leftover}" >&2; exit 1; }'
        cases = (
            # platform: the failing branch replaced.
            (
                "platform",
                "/opt",
                'test -z "${leftover}" || { echo "a test is in the image: ${leftover}" >&2; exit 1; }; \\\n',
                'test -z "${leftover}" || true; \\\n',
            ),
            (
                "platform",
                "/ -xdev",
                'project file is in the image: ${leftover}" >&2; exit 1; }; \\\n',
                'project file is in the image: ${leftover}" >&2; }; \\\n',
            ),
            # credential-proxy: the failing branch replaced.
            (
                "credential-proxy",
                "/ -xdev",
                "{ " + lockfile + "; } && \\\n",
                "{ true; } && \\\n",
            ),
            (
                "credential-proxy",
                "/ -xdev",
                lockfile,
                'test -z "${leftover}" || { echo "a lockfile is in the image: ${leftover}" >&2; true; }',
            ),
            (
                "credential-proxy",
                _GSUTIL,
                'a test or requirements file of gsutil is in the image: ${leftover}" >&2; exit 1; }; } && \\\n',
                'a test or requirements file of gsutil is in the image: ${leftover}" >&2; exit 1; }; } || true && \\\n',
            ),
            # hermes-pruned and mcp-remote-builder: the test of the output replaced.
            (
                "hermes-pruned",
                "/out/opt/hermes",
                'test -z "$(find /out/opt/hermes \\( -path /out/opt/hermes/.venv',
                'true "$(find /out/opt/hermes \\( -path /out/opt/hermes/.venv',
            ),
            (
                "hermes-pruned",
                "/out",
                'test -z "$(find /out \\( -name uv.lock',
                'test -n "$(find /out \\( -name uv.lock',
            ),
            (
                "mcp-remote-builder",
                "/opt/mcp-remote",
                'test -z "$(find /opt/mcp-remote \\( -name uv.lock',
                'echo "$(find /opt/mcp-remote \\( -name uv.lock',
            ),
            (
                "mcp-remote-builder",
                "/opt/mcp-remote",
                "-o -type f -name '*.test.*' \\) -print -quit)\" && \\\n",
                "-o -type f -name '*.test.*' \\) -print -quit)\" || true && \\\n",
            ),
        )
        for stage, root, old, new in cases:
            with self.subTest(stage=stage, root=root, new=new):
                self.assertEqual(1, self.text.count(old), old)
                self.assertIn(
                    f"{stage} does not fail the build on what its find from {root} prints",
                    dockerfile_problems(self._changed(old, new)),
                )

    def test_a_write_after_the_last_check_is_caught(self) -> None:
        for stage in ("platform", "credential-proxy"):
            with self.subTest(stage=stage):
                start = self.text.index(f" AS {stage}\n")
                at = self.text.index("\nUSER 10000:10000\n", start)
                changed = (
                    self.text[:at]
                    + "\nCOPY agents/chat/scripts/ /opt/again/"
                    + self.text[at:]
                )
                self.assertIn(
                    f"{stage} writes to the image after its last check",
                    dockerfile_problems(changed),
                )

    def test_a_pyproject_check_dropped_from_the_copy_is_caught(self) -> None:
        changed = self._changed("test ! -e /out/opt/hermes/pyproject.toml && ", "")
        self.assertIn(
            "hermes-pruned does not check that /out/opt/hermes/pyproject.toml is absent",
            dockerfile_problems(changed),
        )

    def test_web_or_ui_tui_package_json_check_dropped_is_caught(self) -> None:
        changed_web = self._changed("test ! -e /out/opt/hermes/web/package.json && \\\n    ", "")
        self.assertIn(
            "hermes-pruned does not check that /out/opt/hermes/web/package.json is absent",
            dockerfile_problems(changed_web),
        )
        changed_tui = self._changed('and "dependencies" not in d and "devDependencies" not in d', "")
        self.assertIn(
            "hermes-pruned does not strip dependencies from /out/opt/hermes/ui-tui/package.json",
            dockerfile_problems(changed_tui),
        )

    def test_mcp_remote_keeping_a_lockfile_or_its_tests_is_caught(self) -> None:
        removed = [
            "test",
            "package-lock.json",
            "pnpm-lock.yaml",
            "node_modules/.package-lock.json",
        ]
        removal = "rm -rf .git " + " ".join(removed) + " && "
        for path in removed:
            with self.subTest(path=path):
                kept = (
                    "rm -rf .git " + " ".join(r for r in removed if r != path) + " && "
                )
                changed = self._changed(removal, kept)
                self.assertIn(
                    f"mcp-remote-builder does not remove {path}",
                    dockerfile_problems(changed),
                )

    def test_an_install_that_cannot_see_hermes_release_filter_is_caught(self) -> None:
        cases = (
            (
                f"    {_PYPROJECT_COPY} && \\\n",
                "",
                "hermes-upstream-config does not keep Hermes' pyproject.toml",
            ),
            (
                f"    {_PYPROJECT_MOUNT} \\\n",
                "",
                "agent-base's uv install does not mount hermes-upstream-config at /mnt",
            ),
            (
                "    --directory /mnt \\\n",
                "",
                "agent-base's uv install does not run from /mnt, where pyproject.toml is",
            ),
            (
                "    --directory /mnt \\\n",
                "    --directory /opt/hermes \\\n",
                "agent-base's uv install does not run from /mnt, where pyproject.toml is",
            ),
            # The file is kept and then emptied, so uv reads no table.
            (
                f"    {_PYPROJECT_HAS_TABLE} && \\\n",
                f"    {_PYPROJECT_HAS_TABLE} && \\\n    : > {_KEPT_PYPROJECT} && \\\n",
                "hermes-upstream-config does more to the pyproject.toml it keeps than"
                " copy it and check its [tool.uv] table",
            ),
            (
                f"    {_PYPROJECT_HAS_TABLE} && \\\n",
                f"    {_PYPROJECT_HAS_TABLE}; truncate -s 0 {_KEPT_PYPROJECT}; \\\n",
                "hermes-upstream-config does more to the pyproject.toml it keeps than"
                " copy it and check its [tool.uv] table",
            ),
            (
                f"    {_PYPROJECT_HAS_TABLE} && \\\n",
                "",
                "hermes-upstream-config does more to the pyproject.toml it keeps than"
                " copy it and check its [tool.uv] table",
            ),
            # The proof that uv reads the table from /mnt, dropped or weakened.
            (
                "--show-settings --no-cache --python /opt/hermes/.venv/bin/python --directory /mnt ",
                "--show-settings --no-cache --python /opt/hermes/.venv/bin/python --directory / ",
                "agent-base does not prove that uv takes Hermes' [tool.uv] table"
                " from /mnt",
            ),
            (
                "grep -q 'global: Some(' || { echo",
                "grep -q 'global: ' || { echo",
                "agent-base does not prove that uv takes Hermes' [tool.uv] table"
                " from /mnt",
            ),
            (
                'dependency overrides from /mnt/pyproject.toml" >&2; exit 1; }; } && \\\n',
                'dependency overrides from /mnt/pyproject.toml" >&2; }; } && \\\n',
                "agent-base does not prove that uv takes Hermes' [tool.uv] table"
                " from /mnt",
            ),
        )
        for old, new, problem in cases:
            with self.subTest(problem=problem, new=new):
                self.assertIn(problem, dockerfile_problems(self._changed(old, new)))

    def test_gsutil_tests_left_in_or_gsutil_not_started_is_caught(self) -> None:
        cases = (
            (
                " -o -name tests_async -o -name system_tests -o -name testdata \\) -prune",
                " -o -name system_tests -o -name testdata \\) -prune",
                "proxy-tools does not remove gsutil's tests_async directories",
            ),
            (
                'rm -f "${GSUTIL}/gslib/commands/test.py" ',
                "rm -f ",
                "proxy-tools does not remove the gsutil command that imports gslib.tests",
            ),
            (
                'HOME="${scratch}" CLOUDSDK_CONFIG="${scratch}/gcloud" gsutil version -l >/dev/null && \\\n',
                "",
                "proxy-tools does not start gsutil after the removal",
            ),
        )
        for old, new, problem in cases:
            with self.subTest(problem=problem):
                self.assertIn(problem, dockerfile_problems(self._changed(old, new)))

    def test_gsutil_started_before_the_removal_is_caught(self) -> None:
        line = '    HOME="${scratch}" CLOUDSDK_CONFIG="${scratch}/gcloud" gsutil version -l >/dev/null && \\\n'
        moved = self._changed(line, "")
        anchor = "    GSUTIL=/usr/lib/google-cloud-sdk/platform/gsutil && \\\n"
        self.assertIn(anchor, moved)
        moved = moved.replace(
            anchor,
            anchor
            + line.replace('"${scratch}"', "/tmp").replace(
                '"${scratch}/gcloud"', "/tmp"
            ),
            1,
        )
        self.assertIn(
            "proxy-tools does not start gsutil after the removal",
            dockerfile_problems(moved),
        )


class DockerignoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dockerfile = _DOCKERFILE.read_text(encoding="utf-8")
        self.dockerignore = _DOCKERIGNORE.read_text(encoding="utf-8")

    def test_no_directory_a_shipped_stage_copies_brings_a_test(self) -> None:
        self.assertEqual([], context_problems(self.dockerfile, self.dockerignore))

    def test_the_copied_directories_hold_tests_for_the_patterns_to_leave_out(
        self,
    ) -> None:
        directories = copied_directories(self.dockerfile)
        self.assertIn("agents/platform/scripts", directories)
        self.assertIn("agents/platform/skills", directories)
        tests = [path for path in _tracked(directories) if is_test(path)]
        self.assertGreater(
            len(tests), 100, "the reader finds no tests to leave out; it is stale"
        )

    def test_a_dropped_pattern_is_caught(self) -> None:
        for line, path in _IGNORE_LINES.items():
            with self.subTest(line=line.strip()):
                self.assertEqual(
                    [],
                    context_problems(self.dockerfile, self.dockerignore, files=[path]),
                )
                changed = self.dockerignore.replace(line, "", 1)
                self.assertNotEqual(changed, self.dockerignore, line)
                self.assertEqual(
                    [f"a COPY brings a test into an image: {path}"],
                    context_problems(self.dockerfile, changed, files=[path]),
                )

    def test_a_dropped_pattern_is_caught_on_the_files_of_the_tree(self) -> None:
        changed = self.dockerignore.replace("agents/**/test_*.py\n", "", 1)
        found = context_problems(self.dockerfile, changed)
        self.assertGreater(len(found), 100, found)

    def test_an_exception_that_lets_a_test_back_in_is_caught(self) -> None:
        tests = [
            path
            for path in _tracked(copied_directories(self.dockerfile))
            if _TEST_FILE.search(path)
        ]
        changed = self.dockerignore + f"\n!{tests[0]}\n"
        self.assertIn(
            f"a COPY brings a test into an image: {tests[0]}",
            context_problems(self.dockerfile, changed),
        )

    def test_a_test_in_a_tree_no_pattern_covers_is_caught(self) -> None:
        for path in (
            "deploy/shared/defaults/plugins/x/test_x.py",
            "a2a/persona/platform/skills/x/scripts/conftest.py",
            "deploy/shared/defaults/hooks/x/tests/data.json",
        ):
            with self.subTest(path=path):
                self.assertEqual(
                    [f"a COPY brings a test into an image: {path}"],
                    context_problems(self.dockerfile, self.dockerignore, files=[path]),
                )

    def test_a_shipped_module_that_imports_a_test_is_caught(self) -> None:
        shipped = "agents/chat/scripts/imports_a_test.py"
        for statement, module in (
            ("from test_session_kv_server import helper\n", "test_session_kv_server"),
            ("import chat_cases\n", "chat_cases"),
            ("from no_live_kubectl import install\n", "no_live_kubectl"),
            ("from credential_proxy_test_support import _FakeClock\n", "credential_proxy_test_support"),
            ("import no_live_google_auth\n", "no_live_google_auth"),
        ):
            with self.subTest(module=module), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / shipped
                path.parent.mkdir(parents=True)
                path.write_text(f"import os\n{statement}", encoding="utf-8")
                found = context_problems(
                    self.dockerfile,
                    self.dockerignore,
                    files=[shipped],
                    root=Path(directory),
                )
                self.assertEqual(
                    [f"{shipped} ships and imports {module}, which does not"],
                    found,
                )

    def test_the_fixtures_ship(self) -> None:
        self.assertTrue((_REPO / _FIXTURE).is_file(), _FIXTURE)
        self.assertFalse(ignored(_FIXTURE, ignore_rules(self.dockerignore)))
        self.assertFalse(is_test(_FIXTURE))

    def test_nothing_that_ships_names_a_path_the_patterns_leave_out(self) -> None:
        self.assertEqual([], naming_problems(self.dockerignore))

    def test_the_reader_of_names_reads_what_an_agent_is_pointed_at(self) -> None:
        files = _tracked([_AGENTS])
        read = readers(files, _left_out(files, ignore_rules(self.dockerignore)))
        for name in ("SKILL.md", "SOUL.md", "jobs.json", _EVAL_CASE_FILE):
            with self.subTest(name=name):
                self.assertTrue(
                    [path for path in read if posixpath.basename(path) == name],
                    "the reader finds no such file; it is stale",
                )
        self.assertIn(
            "agents/platform/skills/fleet-audit/scripts/fleet_stockout.py", read
        )
        self.assertGreater(len(read), 500)
        self.assertFalse([path for path in read if is_test(path)])

    def test_a_named_path_that_a_pattern_leaves_out_is_caught(self) -> None:
        fixture = "agents/platform/skills/x/scripts/testdata/a.json"
        test = "agents/platform/skills/x/scripts/test_a.py"
        files = [fixture, test, "agents/platform/skills/x/SKILL.md"]
        ignore = self.dockerignore
        self.assertIn(_FIXTURE_PATTERN, ignore.split())
        cases = (
            # An eval case names the path in the image.
            (
                "bench/tasks/x/task.yaml",
                "Read `/opt/data/profiles/platform/skills/x/scripts/testdata/a.json`.",
                "/opt/data/profiles/platform/skills/x/scripts/testdata/a.json",
                fixture,
            ),
            # A skill names it from its own directory, and from a variable.
            (
                "agents/platform/skills/x/SKILL.md",
                "Run `scripts/collect.py --fixture-file scripts/testdata/a.json`",
                "scripts/testdata/a.json",
                fixture,
            ),
            (
                "agents/platform/skills/x/SKILL.md",
                "python3 ${HERMES_HOME}/skills/x/scripts/test_a.py",
                "${HERMES_HOME}/skills/x/scripts/test_a.py",
                test,
            ),
            # A script names it from the repository root, and a directory whole.
            (
                "agents/platform/scripts/run.sh",
                "python3 agents/platform/skills/x/scripts/test_a.py\n",
                "agents/platform/skills/x/scripts/test_a.py",
                test,
            ),
            (
                "agents/platform/cron/jobs.json",
                '{"prompt": "list /opt/defaults/skills/x/scripts/testdata/ first"}',
                "/opt/defaults/skills/x/scripts/testdata",
                "agents/platform/skills/x/scripts/testdata",
            ),
        )
        for reader, text, name, target in cases:
            with self.subTest(reader=reader, name=name):
                self.assertEqual(
                    [
                        f"{reader} names {name}, and .dockerignore leaves {target}"
                        " out of the images"
                    ],
                    naming_problems(ignore, files=files, texts={reader: text}),
                )
        # The same fixture, named with no pattern leaving `testdata` out: it ships.
        kept = ignore.replace(f"{_FIXTURE_PATTERN}\n", "", 1)
        self.assertNotEqual(kept, ignore)
        for reader, text, name, target in cases:
            if target == test:
                continue
            with self.subTest(reader=reader, name=name, patterns="testdata kept"):
                self.assertEqual(
                    [],
                    naming_problems(kept, files=files, texts={reader: text}),
                )

    def test_a_name_that_is_not_a_path_to_a_left_out_file_passes(self) -> None:
        files = ["agents/platform/scripts/test_a.py", "agents/platform/scripts/a.py"]
        for text in (
            "# test_a.py holds the two equal.",
            "see scripts/a.py and https://example.com/x/test_b.py",
            "other/tree/test_a.py",
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    [],
                    naming_problems(
                        self.dockerignore,
                        files=files,
                        texts={"agents/platform/scripts/a.py": text},
                    ),
                )
        # A comment of an eval case is not given to the agent; a field is.
        case = "bench/tasks/x/task.yaml"
        named = "agents/platform/scripts/test_a.py"
        self.assertEqual(
            [],
            naming_problems(
                self.dockerignore,
                files=files,
                texts={case: f"  # ({named}) holds the positive case\n"},
            ),
        )
        self.assertEqual(
            [
                f"{case} names {named}, and .dockerignore leaves {named}"
                " out of the images"
            ],
            naming_problems(
                self.dockerignore, files=files, texts={case: f"prompt: run {named}\n"}
            ),
        )

    def test_a_rooted_name_whose_last_two_parts_also_ship_passes(self) -> None:
        # testdata/providers/github is left out; providers/github ships.
        files = [
            "agents/platform/scripts/providers/github/forge.py",
            "agents/platform/scripts/testdata/providers/github/a.json",
            "agents/platform/scripts/testdata/providers/gitea-only/a.json",
        ]
        reader = "agents/platform/skills/x/SKILL.md"
        self.assertEqual(
            [],
            naming_problems(
                self.dockerignore,
                files=files,
                texts={reader: "run /opt/defaults/scripts/providers/github"},
            ),
        )
        # A rooted name whose last two parts only a left-out path has still fails.
        named = "/opt/defaults/scripts/testdata/providers/gitea-only"
        self.assertEqual(
            [
                f"{reader} names {named}, and .dockerignore leaves"
                " agents/platform/scripts/testdata/providers/gitea-only"
                " out of the images"
            ],
            naming_problems(
                self.dockerignore, files=files, texts={reader: f"run {named}"}
            ),
        )

    def test_no_dockerfile_that_copies_from_agents_has_its_own_ignore_file(
        self,
    ) -> None:
        paths = dockerfiles()
        for path in _ROOT_CONTEXT:
            with self.subTest(path=path):
                self.assertIn(path, paths)
                self.assertTrue(
                    any(
                        _from_agents(i)
                        for i in _instructions(
                            (_REPO / path).read_text(encoding="utf-8")
                        )
                    ),
                    "the reader sees no copy from agents/; it is stale",
                )
        self.assertEqual([], own_ignore_file_problems(_REPO, paths))

    def test_an_ignore_file_of_its_own_is_caught(self) -> None:
        for path in ("deploy/docker/Dockerfile", "a2a/Dockerfile.worker"):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / path).parent.mkdir(parents=True)
                (root / path).write_text(
                    "FROM scratch AS platform\n"
                    "COPY --chown=0:0 agents/platform/scripts/ \\\n"
                    "     /opt/defaults/scripts/\n",
                    encoding="utf-8",
                )
                self.assertEqual([], own_ignore_file_problems(root, [path]))
                (root / (path + _OWN_IGNORE_SUFFIX)).write_text(
                    ".git\n", encoding="utf-8"
                )
                self.assertEqual(
                    [
                        f"{path} copies from agents/ and has {path}{_OWN_IGNORE_SUFFIX},"
                        " which Docker reads in place of the root .dockerignore"
                    ],
                    own_ignore_file_problems(root, [path]),
                )

    def test_an_ignore_file_beside_a_dockerfile_of_another_context_passes(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a2a").mkdir()
            (root / "a2a/Dockerfile.persona").write_text(
                "FROM scratch\nCOPY . /files\n", encoding="utf-8"
            )
            (root / "a2a/Dockerfile.persona.dockerignore").write_text(
                ".DS_Store\n", encoding="utf-8"
            )
            self.assertEqual(
                [], own_ignore_file_problems(root, ["a2a/Dockerfile.persona"])
            )

    def test_the_matcher_reads_patterns_as_docker_does(self) -> None:
        rules = ignore_rules(
            "agents/**/test_*.py\nagents/**/tests\n*.pyc\n**/*.pyc\n!agents/keep/test_kept.py\n"
        )
        for path, expected in (
            ("agents/test_a.py", True),
            ("agents/platform/scripts/test_a.py", True),
            ("agents/platform/scripts/a_test.py", False),
            ("agents/platform/scripts/latest_a.py", False),
            ("scripts/test_a.py", False),
            ("agents/platform/skills/x/tests/data.json", True),
            ("agents/platform/skills/x/tests_extra/data.json", False),
            ("a.pyc", True),
            ("agents/x/a.pyc", True),
            ("agents/keep/test_kept.py", False),
        ):
            with self.subTest(path=path):
                self.assertEqual(expected, ignored(path, rules))


if __name__ == "__main__":
    unittest.main()

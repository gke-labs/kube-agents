"""The agent image leaves out pillow-heif and the three libraries its wheel bundles.

Hermes' venv installs pillow-heif to decode HEIC and HEIF images. Its wheel
carries libx265 (GPL-2.0-or-later), libheif and libde265 (LGPL-3.0-or-later)
in `site-packages/pillow_heif.libs`. deploy/docker/Dockerfile leaves the
package out of the copy `agent-base` starts from (the comment above its
`hermes-upstream` stage has the reasoning), and Hermes still requires it, so
the one uv install of `agent-base` would resolve it again.

These tests read the Dockerfile as instructions, with comments dropped and
continuation lines joined, and hold:

- `hermes-pruned`'s copy excludes the package, its extension module, its
  libraries and its dist-info;
- `hermes-pruned`, `agent-base` and the last `RUN` of `platform` each fail the
  build on a file named for the package or for one of the three libraries;
- the last `RUN` of `platform` fails the build when the package imports;
- `agent-base` asserts, with Hermes' interpreter, that the package does not
  import and that Pillow reads AVIF without it;
- every `uv pip install` of a shipped stage takes
  deploy/docker/python-excluded-packages.txt as `--excludes`, the install's
  `RUN` mounts that file, and `gates` reads it;
- that file names the package.

Each check also runs against a changed copy that breaks it, so a reader that
matches nothing cannot pass. The limits: the reader pins the commands it
knows and does not run the build, and it does not see a package that a
`COPY` from another stage would bring in (tests/test_agent_image_npm_layers.py
holds which stages a shipped stage copies from).
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
_DOCKERFILE = _REPO / "deploy" / "docker" / "Dockerfile"
_EXCLUDED_FILE = _REPO / "deploy" / "docker" / "python-excluded-packages.txt"

_PACKAGE = "pillow-heif"
_EXCLUDES = (
    "--exclude='pillow_heif-*.dist-info'",
    "--exclude=site-packages/pillow_heif",
    "--exclude=site-packages/pillow_heif.libs",
    "--exclude='site-packages/_pillow_heif.*'",
)
# One name per spelling of the package and per bundled library. The package's
# names match anywhere in an entry's name: its extension module is
# `_pillow_heif.<abi>.so`, beside the `pillow_heif` directory.
_NAMES = (
    "-iname '*pillow_heif*'",
    "-iname '*pillow-heif*'",
    "-name 'libx265*'",
    "-name 'libheif*'",
    "-name 'libde265*'",
)
_EXPRESSION = "\\( " + " -o ".join(_NAMES) + " \\)"
# The stage, the tree its check reads, and what follows a command that the
# build stops on: `&&` in a chained RUN, `;` in a RUN that starts `set -eu`.
_CHECKS = (
    ("hermes-pruned", "/out", " && "),
    ("agent-base", "/ -xdev", " && "),
    ("platform", "/ -xdev", "; "),
)
_ERREXIT_RUN = "RUN set -eu; "
_IMPORT_CHECK = (
    '/opt/hermes/.venv/bin/python3 -c "import importlib.util;'
    " assert importlib.util.find_spec('pillow_heif') is None,"
    " 'pillow-heif is importable'\"; "
)
_IMPORTABLE = "'pillow-heif is importable'"
# What agent-base asserts in Hermes' own interpreter, before the uv install.
_BASE_ASSERTS = (
    "assert importlib.util.find_spec('pillow_heif') is None, 'pillow-heif is importable'",
    "assert features.check('avif'), 'Pillow does not read AVIF on its own'",
)
_SHIPPED = ("agent-base", "platform")
_UV_INSTALL = "uv pip install"
_EXCLUDES_OPTION = "--excludes /tmp/python-excluded-packages.txt"
_EXCLUDED_MOUNT = (
    "--mount=type=bind,source=deploy/docker/python-excluded-packages.txt,"
    "target=/tmp/python-excluded-packages.txt"
)
_GATES = re.compile(r"apply_python_overrides\.py gates ([^&;]*)")
_GATES_ARGUMENT = "/tmp/python-excluded-packages.txt"
_COMMENT = "#"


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


def _runs(instructions: list[str]) -> list[str]:
    return [re.sub(r"\s+", " ", i) + " " for i in instructions if i.startswith("RUN")]


def _check(root: str, then: str) -> str:
    return f'test -z "$(find {root} {_EXPRESSION} -print -quit)"{then}'


def excluded_names(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith(_COMMENT)
    ]


def problems(text: str, excluded: str) -> list[str]:
    found: list[str] = []
    stages = _stages(text)

    pruned = " ".join(_runs(stages.get("hermes-pruned", [])))
    for exclude in _EXCLUDES:
        if f" {exclude} " not in pruned:
            found.append(f"hermes-pruned's copy has no {exclude}")

    for stage, root, then in _CHECKS:
        runs = _runs(stages.get(stage, []))
        # The check of the shipped image is in its last RUN: an instruction
        # after it could bring back what it looked for.
        candidates = runs[-1:] if stage == "platform" else runs
        holders = [run for run in candidates if _check(root, then) in run]
        if not holders or (
            then == "; " and not all(r.startswith(_ERREXIT_RUN) for r in holders)
        ):
            found.append(
                f"{stage} does not fail the build on: find {root} {_EXPRESSION}"
            )

    last = _runs(stages.get("platform", []))[-1:]
    if not last or not last[0].startswith(_ERREXIT_RUN) or _IMPORT_CHECK not in last[0]:
        found.append("platform's last RUN does not fail when pillow_heif imports")

    base = " ".join(_runs(stages.get("agent-base", [])))
    for assertion in _BASE_ASSERTS:
        if assertion not in base:
            found.append(f"agent-base does not run: {assertion}")

    installs = 0
    for stage in _SHIPPED:
        for run in _runs(stages.get(stage, [])):
            invocations = [
                part.split("&&", 1)[0] for part in run.split(_UV_INSTALL)[1:]
            ]
            installs += len(invocations)
            if any(_EXCLUDES_OPTION not in i for i in invocations):
                found.append(f"a uv install of {stage} has no {_EXCLUDES_OPTION}")
            if invocations and _EXCLUDED_MOUNT not in run:
                found.append(f"a uv install of {stage} does not mount the file")
    if not installs:
        found.append("no shipped stage has a uv install")

    gates = [
        match.group(1).split()
        for stage in _SHIPPED
        for run in _runs(stages.get(stage, []))
        for match in _GATES.finditer(run)
    ]
    if not gates or any(arguments[-1:] != [_GATES_ARGUMENT] for arguments in gates):
        found.append("gates does not read the excluded-packages file")

    if _PACKAGE not in excluded_names(excluded):
        found.append(f"python-excluded-packages.txt does not name {_PACKAGE}")
    return found


class AgentImageLeavesOutPillowHeifTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _DOCKERFILE.read_text(encoding="utf-8")
        self.excluded = _EXCLUDED_FILE.read_text(encoding="utf-8")

    def _changed(self, old: str, new: str, count: int = 1) -> str:
        self.assertEqual(count, self.text.count(old), old)
        return self.text.replace(old, new)

    def _stage_changed(self, stage: str, old: str, new: str) -> str:
        """The Dockerfile with `old` replaced once, inside `stage` only."""
        start = self.text.index(f" AS {stage}\n")
        end = self.text.find("\nFROM ", start)
        end = len(self.text) if end == -1 else end
        body = self.text[start:end]
        self.assertIn(old, body, f"{stage}: {old}")
        return self.text[:start] + body.replace(old, new, 1) + self.text[end:]

    def test_the_dockerfile_leaves_the_package_out_and_checks_it(self) -> None:
        self.assertEqual([], problems(self.text, self.excluded))

    def test_a_dropped_assertion_of_agent_base_is_caught(self) -> None:
        for assertion in _BASE_ASSERTS:
            with self.subTest(assertion=assertion):
                changed = self._stage_changed("agent-base", assertion, "pass")
                self.assertIn(
                    f"agent-base does not run: {assertion}",
                    problems(changed, self.excluded),
                )

    def test_a_dropped_exclude_is_caught(self) -> None:
        for exclude in _EXCLUDES:
            with self.subTest(exclude=exclude):
                changed = self._changed(f" {exclude} ", " ")
                self.assertIn(
                    f"hermes-pruned's copy has no {exclude}",
                    problems(changed, self.excluded),
                )

    def test_a_name_dropped_from_a_check_is_caught_in_every_stage(self) -> None:
        for stage, root, _ in _CHECKS:
            for name in _NAMES:
                with self.subTest(stage=stage, name=name):
                    narrowed = _EXPRESSION.replace(f"{name} -o ", "").replace(
                        f" -o {name}", ""
                    )
                    self.assertNotEqual(_EXPRESSION, narrowed)
                    changed = self._stage_changed(
                        stage,
                        f"find {root} {_EXPRESSION}",
                        f"find {root} {narrowed}",
                    )
                    self.assertIn(
                        f"{stage} does not fail the build on: find {root} {_EXPRESSION}",
                        problems(changed, self.excluded),
                    )

    def test_a_check_whose_result_is_not_used_is_caught(self) -> None:
        for stage, root, then in _CHECKS:
            check = _check(root, then).rstrip()
            for new in (
                check.replace("test -z", "test -n", 1),
                check.replace("test -z", "echo", 1),
                check[: -len(then.strip())] + " || true" + then.rstrip(),
            ):
                with self.subTest(stage=stage, new=new):
                    changed = self._stage_changed(stage, check, new)
                    self.assertIn(
                        f"{stage} does not fail the build on: find {root} {_EXPRESSION}",
                        problems(changed, self.excluded),
                    )

    def test_a_tree_hidden_from_a_check_is_caught(self) -> None:
        for stage, root, _ in _CHECKS:
            for new in (
                f"find {root} -path '*/site-packages' -prune -o {_EXPRESSION}",
                f"find {root}/usr {_EXPRESSION}",
            ):
                with self.subTest(stage=stage, new=new):
                    changed = self._stage_changed(
                        stage, f"find {root} {_EXPRESSION}", new
                    )
                    self.assertIn(
                        f"{stage} does not fail the build on: find {root} {_EXPRESSION}",
                        problems(changed, self.excluded),
                    )

    def test_a_platform_check_that_is_not_in_the_last_run_is_caught(self) -> None:
        start = self.text.index(" AS platform\n")
        at = self.text.index("\nUSER 10000:10000\n", start)
        changed = self.text[:at] + "\nRUN true" + self.text[at:]
        found = problems(changed, self.excluded)
        self.assertIn(
            f"platform does not fail the build on: find / -xdev {_EXPRESSION}", found
        )
        self.assertIn(
            "platform's last RUN does not fail when pillow_heif imports", found
        )

    def test_a_last_run_without_errexit_is_caught(self) -> None:
        opener = "\nRUN set -eu; \\\n"
        start = self.text.rindex(opener, 0, self.text.rindex(_IMPORTABLE))
        changed = (
            self.text[:start]
            + opener.replace("-eu", "-u")
            + self.text[start + len(opener) :]
        )
        found = problems(changed, self.excluded)
        self.assertIn(
            f"platform does not fail the build on: find / -xdev {_EXPRESSION}", found
        )
        self.assertIn(
            "platform's last RUN does not fail when pillow_heif imports", found
        )

    def test_a_dropped_or_weakened_import_check_is_caught(self) -> None:
        line = _IMPORT_CHECK.rstrip()
        for new in (
            "",
            line[:-1] + " || true;",
            line.replace("is None", "is not None"),
        ):
            with self.subTest(new=new):
                changed = self._stage_changed("platform", line, new)
                self.assertIn(
                    "platform's last RUN does not fail when pillow_heif imports",
                    problems(changed, self.excluded),
                )

    def test_an_install_without_the_option_is_caught(self) -> None:
        for old in (
            f"    {_EXCLUDES_OPTION} \\\n",
            f"--override /tmp/python-security-overrides.txt {_EXCLUDES_OPTION} $(",
        ):
            with self.subTest(old=old):
                changed = self._changed(old, old.replace(_EXCLUDES_OPTION, ""))
                self.assertIn(
                    f"a uv install of agent-base has no {_EXCLUDES_OPTION}",
                    problems(changed, self.excluded),
                )

    def test_a_new_install_without_the_option_is_caught(self) -> None:
        platform = "FROM agent-base AS platform\n"
        changed = self._changed(
            platform,
            platform
            + "RUN /usr/local/bin/uv pip install --python /opt/hermes/.venv/bin/python 'hermes-agent[slack]'\n",
        )
        found = problems(changed, self.excluded)
        self.assertIn(f"a uv install of platform has no {_EXCLUDES_OPTION}", found)
        self.assertIn("a uv install of platform does not mount the file", found)

    def test_a_dropped_mount_is_caught(self) -> None:
        changed = self._changed(f"    {_EXCLUDED_MOUNT} \\\n", "")
        self.assertIn(
            "a uv install of agent-base does not mount the file",
            problems(changed, self.excluded),
        )

    def test_gates_without_the_file_is_caught(self) -> None:
        changed = self._changed(
            " \\\n      /tmp/python-excluded-packages.txt && \\\n", " && \\\n"
        )
        self.assertIn(
            "gates does not read the excluded-packages file",
            problems(changed, self.excluded),
        )

    def test_a_file_that_does_not_name_the_package_is_caught(self) -> None:
        for excluded in (
            self.excluded.replace(f"\n{_PACKAGE}\n", "\n"),
            self.excluded.replace(f"\n{_PACKAGE}\n", f"\n# {_PACKAGE}\n"),
        ):
            self.assertNotEqual(self.excluded, excluded)
            self.assertIn(
                f"python-excluded-packages.txt does not name {_PACKAGE}",
                problems(self.text, excluded),
            )


if __name__ == "__main__":
    unittest.main()

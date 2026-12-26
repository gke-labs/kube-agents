"""The agent image ships no pip wheel.

The Hermes image installs Debian's python3-venv. That package brings the
standard library's ensurepip and two wheels under /usr/share/python-wheels
(python3-pip-whl and python3-setuptools-whl), which `python3 -m venv` copies
into a new environment. A scanner reports the pip in the wheel
(CVE-2026-8643), and Debian has no fixed package for trixie. Nothing in
the image runs it: uv made Hermes' venv and does every install, and no step
calls `python3 -m venv` or ensurepip. So the `hermes-cleaned` stage of
deploy/docker/Dockerfile purges python3-venv with what it brought. That stage
is not shipped: `agent-base` copies its tree in as one layer, so no layer of a
pushed image holds the wheel.

These tests read the Dockerfile as instructions and hold:

- `hermes-cleaned` purges python3-venv with `--auto-remove`, before it reads
  the archive;
- after the purge it fails the build if one of the three packages is still
  installed, if /usr/share/python-wheels is there, if a pip or setuptools wheel
  is under /usr, or if ensurepip still runs;
- it does not list python3-venv among the packages the image needs;
- the last `RUN` of `platform` looks for the three packages and the directory
  again;
- no shipped stage installs one of the packages, calls `python3 -m venv`,
  ensurepip or pip, installs pip or setuptools with uv, or seeds a `uv venv`.

Each check also runs against a changed copy of the Dockerfile that breaks it.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from test_agent_image_npm_layers import _stages

_DOCKERFILE = Path(__file__).resolve().parents[1] / "deploy" / "docker" / "Dockerfile"

_STAGE = "hermes-cleaned"
_LAST = "platform"
_SHIPPED = ("agent-base", "platform")
_PACKAGES = ("python3-venv", "python3-pip-whl", "python3-setuptools-whl")
_WHEELS = "/usr/share/python-wheels"

_PURGE = re.compile(r"apt-get purge -y --auto-remove ([^;]*);")
_PURGED = "python3-venv"
_ARCHIVE_READ = "apt-get update;"
_GONE_LOOP = re.compile(
    r"for package in ([^;]*); do if dpkg-query [^;|]*\| grep -q '\^\.i'; then echo \"still installed after the purge[^;]*; exit 1; fi; done"
)
_NEEDED_LOOP = re.compile(r"for package in ([^;]*); do dpkg-query [^;]*\|\| \{ echo \"the purge took a package")
_NO_DIRECTORY = f"test ! -e {_WHEELS};"
_NO_WHEEL = "test -z \"$(find /usr \\( -iname 'pip-*.whl' -o -iname 'setuptools-*.whl' \\) -print -quit)\";"
_NO_ENSUREPIP = "if python3 -m ensurepip --version >/dev/null 2>&1; then echo \"ensurepip still runs after the purge\" >&2; exit 1; fi;"
_BACK_LOOP = re.compile(
    r"for package in ([^;]*); do if dpkg-query [^;|]*\| grep -q '\^\.i'; then echo \"purged in hermes-cleaned and back in the image[^;]*; exit 1; fi; done"
)

# What brings the wheel into a shipped stage, or needs it there. A check that a
# package is absent names it after `for package in`, not after `install`.
_BRINGS = re.compile(
    r"apt(?:-get)?\s[^;&|]*\binstall\b[^;&|]*\s(?:python3(?:\.\d+)?-venv|python3-pip(?:-whl)?|python3-setuptools-whl)\b"
    r"|\s-m\s+(?:venv|ensurepip|pip)\b"
    r"|(?<!uv )\bpip3?\s+install\b"
    r"|\buv pip install\b[^;&|]*\s(?:pip|setuptools)(?:[=<>~!\s]|$)"
    r"|\buv venv\b[^;&|]*\s--seed\b"
)


def _spaces(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _names(match: re.Match[str] | None) -> list[str]:
    return match.group(1).split() if match else []


def problems(text: str) -> list[str]:
    found: list[str] = []
    stages = _stages(text)

    for name in _SHIPPED:
        for instruction in stages.get(name, []):
            if instruction.startswith("RUN") and _BRINGS.search(instruction):
                found.append(f"{name} brings or runs pip, venv or ensurepip: {instruction[:80]}")

    runs = [_spaces(i) for i in stages.get(_STAGE, []) if i.startswith("RUN") and _PURGE.search(_spaces(i))]
    if len(runs) != 1:
        found.append(f"{_STAGE} does not purge in one RUN")
        return found
    run = runs[0]
    purges = [m for m in _PURGE.finditer(run) if _PURGED in m.group(1).split()]
    if len(purges) != 1:
        found.append(f"{_STAGE} does not purge {_PURGED} with --auto-remove")
        return found
    if run.find(_ARCHIVE_READ) < purges[0].end():
        found.append(f"{_STAGE} does not purge {_PURGED} before it reads the archive")
    after = run[purges[0].end() :]
    gone = _names(_GONE_LOOP.search(after))
    for package in _PACKAGES:
        if package not in gone:
            found.append(f"{_STAGE} does not fail on {package} left installed")
    if _PURGED in _names(_NEEDED_LOOP.search(after)):
        found.append(f"{_STAGE} lists {_PURGED} as a package the image needs")
    for check, what in (
        (_NO_DIRECTORY, f"{_WHEELS} left in place"),
        (_NO_WHEEL, "a pip or setuptools wheel under /usr"),
        (_NO_ENSUREPIP, "an ensurepip that still runs"),
    ):
        if check not in after:
            found.append(f"{_STAGE} does not fail on {what}")

    last = [_spaces(i) for i in stages.get(_LAST, []) if i.startswith("RUN")]
    final = last[-1] if last else ""
    back = _names(_BACK_LOOP.search(final))
    for package in _PACKAGES:
        if package not in back:
            found.append(f"the last RUN of {_LAST} does not look for {package}")
    if _NO_DIRECTORY not in final:
        found.append(f"the last RUN of {_LAST} does not look for {_WHEELS}")
    return found


class AgentImageNoPipWheelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _DOCKERFILE.read_text()

    def _changed(self, old: str, new: str, count: int = 1) -> str:
        changed = self.text.replace(old, new, count)
        self.assertNotEqual(changed, self.text, old)
        return changed

    def _caught(self, changed: str, problem: str) -> None:
        self.assertIn(problem, "\n".join(problems(changed)))

    def test_the_dockerfile_keeps_the_pip_wheel_out(self) -> None:
        self.assertEqual([], problems(self.text))

    def test_a_purge_that_keeps_python3_venv_is_caught(self) -> None:
        self._caught(
            self._changed("python3-dev python3-venv libffi-dev", "python3-dev libffi-dev"),
            "does not purge python3-venv with --auto-remove",
        )

    def test_a_purge_after_the_archive_read_is_caught(self) -> None:
        moved = self._changed("python3-dev python3-venv libffi-dev", "python3-dev libffi-dev")
        moved = moved.replace(
            "    apt-get update; \\\n", "    apt-get update; \\\n    apt-get purge -y --auto-remove python3-venv; \\\n", 1
        )
        self._caught(moved, "before it reads the archive")

    def test_a_package_dropped_from_the_check_is_caught(self) -> None:
        listed = "libcups2t64 " + " ".join(_PACKAGES) + "; do"
        for package in _PACKAGES:
            kept = " ".join(name for name in _PACKAGES if name != package)
            with self.subTest(package=package):
                self._caught(
                    self._changed(listed, f"libcups2t64 {kept}; do"),
                    f"does not fail on {package} left installed",
                )

    def test_a_check_loop_that_cannot_fail_is_caught(self) -> None:
        for message, problem in (
            ('echo "still installed after the purge: ${package}" >&2; exit 1; \\\n', "does not fail on python3-venv left installed"),
            (
                'echo "purged in hermes-cleaned and back in the image: ${package}" >&2; exit 1; fi',
                "the last RUN of platform does not look for python3-venv",
            ),
        ):
            with self.subTest(message=message):
                self._caught(self._changed(message, message.replace(" exit 1;", "")), problem)

    def test_python3_venv_named_as_needed_is_caught(self) -> None:
        self._caught(
            self._changed(
                "for package in python3 python-is-python3 ",
                "for package in python3 python3-venv python-is-python3 ",
            ),
            "lists python3-venv as a package the image needs",
        )

    def test_a_dropped_file_check_is_caught(self) -> None:
        for check, problem in (
            (f"    test ! -e {_WHEELS}; \\\n    test -z", "/usr/share/python-wheels left in place"),
            ("-o -iname 'setuptools-*.whl' ", "a pip or setuptools wheel under /usr"),
            ("    if python3 -m ensurepip --version >/dev/null 2>&1; then", "an ensurepip that still runs"),
        ):
            with self.subTest(check=check):
                self._caught(self._changed(check, "    test -z" if check.endswith("test -z") else ""), problem)

    def test_a_dropped_check_in_the_last_run_is_caught(self) -> None:
        self._caught(
            self._changed(
                "    for package in python3-venv python3-pip-whl python3-setuptools-whl; do \\\n",
                "    for package in python3-venv; do \\\n",
            ),
            "the last RUN of platform does not look for python3-pip-whl",
        )
        self._caught(
            self._changed(f"    test ! -e {_WHEELS}; \\\n    test ! -e /root/.cache;", "    test ! -e /root/.cache;"),
            "the last RUN of platform does not look for /usr/share/python-wheels",
        )

    def test_a_shipped_stage_that_brings_or_runs_pip_is_caught(self) -> None:
        for line in (
            "RUN apt-get update && apt-get install -y --no-install-recommends python3-venv",
            "RUN apt-get install -y python3.13-venv",
            "RUN apt-get install -y curl python3-pip",
            "RUN python3 -m venv /opt/env",
            "RUN /opt/hermes/.venv/bin/python3 -m ensurepip --upgrade",
            "RUN python3 -m pip install requests",
            "RUN pip install requests",
            "RUN pip3 install requests",
            "RUN /usr/local/bin/uv pip install --python /opt/hermes/.venv/bin/python pip",
            "RUN /usr/local/bin/uv pip install --python /opt/hermes/.venv/bin/python requests setuptools==80.0.0",
            "RUN /usr/local/bin/uv venv --seed /tmp/env",
        ):
            with self.subTest(line=line):
                self._caught(
                    self._changed("FROM agent-base AS platform\n", f"FROM agent-base AS platform\n{line}\n"),
                    "platform brings or runs pip, venv or ensurepip",
                )

    def test_an_absence_check_or_a_uv_install_is_not_caught(self) -> None:
        for line in (
            "RUN for package in python3-venv python3-pip-whl; do dpkg-query -W ${package}; done",
            "RUN /usr/local/bin/uv pip install --no-cache --python /opt/hermes/.venv/bin/python pysocks",
            "RUN /usr/local/bin/uv venv /tmp/env",
        ):
            with self.subTest(line=line):
                changed = self._changed("FROM agent-base AS platform\n", f"FROM agent-base AS platform\n{line}\n")
                self.assertEqual([], problems(changed))


if __name__ == "__main__":
    unittest.main()

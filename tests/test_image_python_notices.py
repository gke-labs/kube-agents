"""Each image that installs Python packages ships their license files.

The build runs hack/licenses/python_notices.py with the interpreter whose
packages the image ships, and the script fails the build on a distribution
that carries no license text (tests/test_python_notices.py). Held here, for
each such image: the script runs, it writes to the one directory the docs
name, it runs after the last install of the stage and after the installer is
removed, and the script is no program of the image. Where the build reaches
the script through a mount, no layer holds it. The replay-proxy build cannot
(one of its builders has no mounts), so it copies the script in and removes it:
the file is gone from the image's filesystem and stays in the layer of the
COPY. Each check also runs against a changed copy that breaks it, so a reader
that matches nothing cannot pass.

The limit: these tests read the Dockerfile's text. They do not run the build.

    python3 -m unittest tests/test_image_python_notices.py
"""

from __future__ import annotations

import pathlib
import re
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCS_PAGE = REPO_ROOT / "docs" / "site" / "src" / "content" / "docs" / "reference" / "third-party-software.md"
NOTICES_DIR = "/usr/share/licenses/python-packages"
SAVE = re.compile(r"python_notices\.py save (\S+)")
#: What changes the installed packages: pip, pip3, a versioned pip (pip3.14)
#: or `uv pip` installing or removing, with or without options before the
#: subcommand, `uv sync` and `uv add`. `uv pip install --show-settings` prints
#: uv's settings and installs nothing.
INSTALL = re.compile(
    r"\bpip(?:3(?:\.\d+)?)?(?:\s+-\S+)*\s+(?:install|uninstall)\b(?! --show-settings)|\buv(?:\s+-\S+)*\s+(?:sync|add)\b"
)
#: Where the save's command ends: the next operator of the shell. Only `&&`, or
#: the end of the RUN, makes a save that fails fail the build: after `||`, `;`,
#: `|` or `&` the RUN goes on.
COMMAND_END = re.compile(r"&&|\|\||[;|&]")
THEN = "&&"
#: An `rm`, with or without options, of one path and nothing longer.
REMOVES = r"\brm(?:\s+-\S+)*\s+{path}(?=\s|;|&|\||$)"
#: A file put into a site-packages or dist-packages directory by hand: a COPY
#: or ADD that names one, or a command of a RUN that writes to one.
SITE_PACKAGES_WRITE = re.compile(
    r"^(?:COPY|ADD)\b.*(?:site|dist)-packages|\b(?:cp|mv|install|ln|tee|tar|unzip)\b[^;&|]*(?:site|dist)-packages|>>?\s*\S*(?:site|dist)-packages"
)
APT_PIP_PURGE = "apt-get purge -y --auto-remove python3-pip"
REPLAY_PROXY = "examples/inference-replay/replay-proxy/Dockerfile"
SANDBOX = "deploy/sandbox/Dockerfile"
AGENT = "deploy/docker/Dockerfile"
#: How a stage of deploy/docker/Dockerfile reaches the script: a mount, which leaves no file in a layer.
MOUNT = "--mount=type=bind,source=hack/licenses,target=/mnt "
EXCEPTIONS = REPO_ROOT / "hack" / "licenses" / "python-notice-exceptions.txt"
#: Packages of python-notice-exceptions.txt that agent-base installs (outside hermes-upstream), so agent-base pins them to the list's version.
AGENT_BASE_EXCEPTIONS = ("primp",)
AGENT_BASE_UV_INSTALL = "/usr/local/bin/uv pip install "
SHOW_SETTINGS_FLAG = "--show-settings"
COMMENT_PREFIX = "#"
EXCEPTION_SEPARATOR = "=="


def instructions(text: str, stage: str | None = None) -> list[str]:
    """The Dockerfile's instructions, comments dropped and continuation lines joined; of one stage when named."""
    found: list[str] = []
    current = ""
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        current += line.rstrip()
        if current.endswith("\\"):
            current = current[:-1] + " "
            continue
        if current.strip():
            found.append(re.sub(r"\s+", " ", current.strip()))
        current = ""
    if stage is None:
        return found
    in_stage, kept = False, []
    for instruction in found:
        if instruction.startswith("FROM "):
            in_stage = instruction.endswith(f" AS {stage}")
            continue
        if in_stage:
            kept.append(instruction)
    return kept


def changes_packages(instruction: str) -> bool:
    return bool(INSTALL.search(instruction) or SITE_PACKAGES_WRITE.search(instruction))


def faults(stage_instructions: list[str], uninstall: str | None, script_path: str | None) -> list[str]:
    """What is wrong with a stage's notices step; `script_path` is a script a COPY brought into the image."""
    saves = [(index, instruction) for index, instruction in enumerate(stage_instructions) if SAVE.search(instruction)]
    if len(saves) != 1:
        return [f"{len(saves)} instructions run python_notices.py save, expected 1"]
    index, run = saves[0]
    found = []
    if not run.startswith("RUN "):
        found.append("the save is not in a RUN")
    if SAVE.findall(run) != [NOTICES_DIR]:
        found.append(f"the save does not write to {NOTICES_DIR} once")
    save_at = SAVE.search(run).start()
    save_end = COMMAND_END.search(run, save_at)
    if save_end is not None and save_end.group() != THEN:
        found.append(f"a save that fails does not fail the RUN: `{save_end.group()}` follows it")
    after = [run[save_at:], *stage_instructions[index + 1 :]]
    if any(changes_packages(later) for later in after):
        found.append("a package install comes after the save")
    if uninstall is not None and not 0 <= run.find(uninstall) < save_at:
        found.append(f"`{uninstall}` does not come before the save")
    if script_path is not None and not re.search(REMOVES.format(path=re.escape(script_path)), run[save_at:]):
        found.append(f"the RUN does not remove {script_path} after the save")
    return found


def agent_base_exception_pins(exceptions_text: str) -> dict[str, str]:
    """Expected `<package>==<version>` pins from python-notice-exceptions.txt for AGENT_BASE_EXCEPTIONS."""
    expected: dict[str, str] = {}
    for raw in exceptions_text.splitlines():
        line = raw.strip()
        if not line or line.startswith(COMMENT_PREFIX):
            continue
        label = line.split()[0]
        package, _, version = label.partition(EXCEPTION_SEPARATOR)
        if package in AGENT_BASE_EXCEPTIONS and version:
            expected[package] = f"{package}{EXCEPTION_SEPARATOR}{version}"
    return expected


def agent_base_exception_faults(stage_instructions: list[str], exceptions_text: str) -> list[str]:
    """Faults when a package of AGENT_BASE_EXCEPTIONS is not pinned in agent-base to its python-notice-exceptions.txt version."""
    expected = agent_base_exception_pins(exceptions_text)
    missing_from_list = [package for package in AGENT_BASE_EXCEPTIONS if package not in expected]
    if missing_from_list:
        return [f"AGENT_BASE_EXCEPTIONS names a package absent from python-notice-exceptions.txt: {missing_from_list}"]
    installed_words: set[str] = set()
    for instruction in stage_instructions:
        for segment in instruction.split(AGENT_BASE_UV_INSTALL)[1:]:
            command = segment.split(THEN, 1)[0]
            if SHOW_SETTINGS_FLAG in command.split():
                continue
            installed_words.update(command.split())
    return [f"agent-base does not pin {pin} to match python-notice-exceptions.txt" for pin in expected.values() if pin not in installed_words]


class ImagePythonNoticesTest(unittest.TestCase):
    def test_the_reader_joins_lines_and_keeps_one_stage(self):
        text = "FROM a AS one\nRUN x \\\n  # a comment\n  && y\nFROM b AS two\nCOPY p q\n"
        self.assertEqual(instructions(text), ["FROM a AS one", "RUN x && y", "FROM b AS two", "COPY p q"])
        self.assertEqual(instructions(text, "two"), ["COPY p q"])

    def test_the_reader_sees_each_way_the_packages_change(self):
        for instruction in (
            "RUN pip install x",
            "RUN python3 -m pip install x",
            "RUN pip3 install x",
            "RUN pip uninstall -y x",
            "RUN pip --no-cache-dir install x",
            "RUN pip -q install x",
            "RUN pip3.14 install x",
            "RUN uv pip --no-cache install x",
            "RUN uv --quiet sync",
            "RUN /usr/local/bin/uv pip install x",
            "RUN uv pip uninstall x",
            "RUN uv sync --frozen",
            "RUN cd /app && uv add x",
            "COPY vendored/ /usr/local/lib/python3.14/site-packages/vendored/",
            "COPY vendored/ /usr/local/lib/python3.14/dist-packages/vendored/",
            "ADD x.tar /opt/hermes/.venv/lib/python3.13/site-packages/",
            "RUN cp -r /tmp/x /usr/local/lib/python3.14/site-packages/x",
            "RUN cp -r /tmp/x /usr/local/lib/python3.14/dist-packages/x",
            "RUN echo x > /usr/local/lib/python3.14/site-packages/x.pth",
            "RUN tar -xf x.tar -C /usr/local/lib/python3.14/site-packages",
        ):
            with self.subTest(instruction):
                self.assertTrue(changes_packages(instruction))
        for instruction in (
            "RUN uv pip install --show-settings x",
            "RUN python3 -c 'import pip'",
            "RUN find /usr/local/lib/python3.14/site-packages -name '*.pyc' | wc -l",
            "RUN find /usr/local/lib/python3.14/dist-packages -name '*.pyc' | wc -l",
            "RUN hermes plugins install x",
            "COPY scripts/ /opt/defaults/scripts/",
        ):
            with self.subTest(instruction):
                self.assertFalse(changes_packages(instruction))

    def test_the_script_is_removed_by_an_rm_of_that_path_only(self):
        stage = "RUN pip uninstall -y pip && python3 -B /tmp/python_notices.py save /usr/share/licenses/python-packages && {rm}"
        check = lambda rm: faults([stage.format(rm=rm)], "pip uninstall -y pip", "/tmp/python_notices.py")  # noqa: E731
        for rm in ("rm /tmp/python_notices.py", "rm -f /tmp/python_notices.py", "rm -f -- /tmp/python_notices.py && true", "rm /tmp/python_notices.py; true"):
            with self.subTest(rm):
                self.assertEqual(check(rm), [])
        for rm in ("rm /tmp/python_notices.py.bak", "rm -f /tmp/python_notices.pyc", "echo rm /tmp/other", "true"):
            with self.subTest(rm):
                self.assertEqual(check(rm), ["the RUN does not remove /tmp/python_notices.py after the save"])

    def test_replay_proxy(self):
        text = (REPO_ROOT / REPLAY_PROXY).read_text()
        check = lambda changed: faults(instructions(changed), APT_PIP_PURGE, "/tmp/python_notices.py")  # noqa: E731
        self.assertEqual(check(text), [])
        self.assertIn("COPY python_notices.py /tmp/python_notices.py", instructions(text))
        save_line = "    && python3 -B /tmp/python_notices.py save /usr/share/licenses/python-packages \\\n"
        uninstall_line = f"    && DEBIAN_FRONTEND=noninteractive {APT_PIP_PURGE} \\\n"
        self.assertIn(save_line, text)
        self.assertIn(uninstall_line, text)
        broken = {
            "no save": text.replace(save_line, ""),
            "another directory": text.replace(NOTICES_DIR, "/tmp/notices"),
            "the installer stays": text.replace(uninstall_line, ""),
            "the save is before the removal": text.replace(uninstall_line, "").replace(save_line, save_line + uninstall_line),
            "the script stays": text.replace("    && rm /tmp/python_notices.py\n", "    && true\n"),
            "an install after the save": text + "RUN pip install more\n",
        }
        for name, changed in broken.items():
            with self.subTest(name):
                self.assertNotEqual(changed, text)
                self.assertNotEqual(check(changed), [])

    def test_sandbox(self):
        text = (REPO_ROOT / SANDBOX).read_text()
        check = lambda changed: faults(instructions(changed), APT_PIP_PURGE, None)  # noqa: E731
        self.assertEqual(check(text), [])
        run = next(line for line in instructions(text) if SAVE.search(line))
        self.assertTrue(
            run.startswith("RUN " + MOUNT + "--mount=type=bind,source=deploy/sandbox/python,target=/srv "),
            "the script or sandbox requirements directory is not mounted",
        )
        self.assertFalse([line for line in instructions(text) if line.startswith(("COPY", "ADD")) and "python_notices.py" in line], "a COPY puts the script in a layer")
        save_line = "    python3 -B /mnt/python_notices.py save /usr/share/licenses/python-packages\n"
        uninstall_line = f"    DEBIAN_FRONTEND=noninteractive {APT_PIP_PURGE} && \\\n"
        self.assertIn(save_line, text)
        self.assertIn(uninstall_line, text)
        broken = {
            "no save": text.replace(save_line, ""),
            "another directory": text.replace(NOTICES_DIR, "/tmp/notices"),
            "the installer stays": text.replace(uninstall_line, ""),
            "an install after the save": text + "RUN pip install more\n",
            "a file put into site-packages after the save": text + "COPY extra/ /usr/local/lib/python3.14/site-packages/extra/\n",
            "a file put into dist-packages after the save": text + "COPY extra/ /usr/local/lib/python3.14/dist-packages/extra/\n",
        }
        for name, changed in broken.items():
            with self.subTest(name):
                self.assertNotEqual(changed, text)
                self.assertNotEqual(check(changed), [])

    def test_credential_proxy(self):
        text = (REPO_ROOT / AGENT).read_text()
        uninstall = APT_PIP_PURGE
        check = lambda changed: faults(instructions(changed, "proxy-tools"), uninstall, None)  # noqa: E731
        self.assertEqual(check(text), [])
        save_line = "    python3 -B /mnt/python_notices.py save /usr/share/licenses/python-packages && \\\n"
        self.assertEqual(text.count(save_line), 1)
        run = next(line for line in instructions(text, "proxy-tools") if SAVE.search(line))
        self.assertTrue(run.startswith("RUN " + MOUNT), "the script is not mounted on /mnt")
        broken = {
            "no save": text.replace(save_line, ""),
            "another directory": text.replace(save_line, save_line.replace(NOTICES_DIR, "/tmp/notices")),
            "the installer stays": text.replace(f"    DEBIAN_FRONTEND=noninteractive {uninstall} && \\\n", ""),
            "an install after the save": text.replace("FROM proxy-tools AS credential-proxy\n", "RUN python3 -m pip install more\nFROM proxy-tools AS credential-proxy\n"),
            "a save whose failure passes": text.replace(save_line, save_line.replace(" && \\\n", " || true && \\\n")),
            "a save the RUN does not wait for": text.replace(save_line, save_line.replace(" && \\\n", "; \\\n")),
        }
        for name, changed in broken.items():
            with self.subTest(name):
                self.assertNotEqual(changed, text)
                self.assertNotEqual(check(changed), [])
        self.assertFalse(
            [line for line in instructions(text, "credential-proxy") if changes_packages(line)],
            "the credential-proxy stage installs a package after proxy-tools saved the notices",
        )

    def test_platform_agent(self):
        text = (REPO_ROOT / AGENT).read_text()
        check = lambda changed: faults(instructions(changed, "agent-base"), None, None)  # noqa: E731
        self.assertEqual(check(text), [])
        save = "/opt/hermes/.venv/bin/python3 -B /mnt/python_notices.py save /usr/share/licenses/python-packages --exceptions /mnt/python-notice-exceptions.txt --strict"
        self.assertEqual(text.count(save), 1, "the Hermes venv's interpreter does not run the save with the exceptions list, strictly")
        run = next(line for line in instructions(text, "agent-base") if SAVE.search(line))
        self.assertTrue(run.startswith("RUN " + MOUNT), "the script is not mounted on /mnt")
        platform = "FROM agent-base AS platform\n"
        broken = {
            "no save": text.replace(save, "true"),
            "another directory": text.replace(save, save.replace(NOTICES_DIR, "/tmp/notices")),
            "an install after the save": text.replace(platform, "RUN /usr/local/bin/uv pip install more\n" + platform),
            "a save whose failure passes": text.replace(save + " && \\\n", save + " || true && \\\n"),
            "a save in a group whose failure passes": text.replace(save, "{ " + save + " || true; }"),
            "a save whose output goes to a pipe": text.replace(save + " && \\\n", save + " | cat && \\\n"),
        }
        for name, changed in broken.items():
            with self.subTest(name):
                self.assertNotEqual(changed, text)
                self.assertNotEqual(check(changed), [])
        self.assertFalse(
            [line for line in instructions(text, "platform") if changes_packages(line)],
            "the platform stage installs a package after agent-base saved the notices",
        )
        self.assertTrue([line for line in instructions(text.replace(platform, platform + "RUN uv pip install more\n"), "platform") if changes_packages(line)])
        exceptions_text = EXCEPTIONS.read_text()
        self.assertEqual(agent_base_exception_faults(instructions(text, "agent-base"), exceptions_text), [])
        pins = agent_base_exception_pins(exceptions_text)
        for package in AGENT_BASE_EXCEPTIONS:
            pin = pins[package]
            with self.subTest(pin):
                pin_line = f"    {pin} \\\n"
                self.assertIn(pin_line, text)
                self.assertNotEqual(
                    agent_base_exception_faults(instructions(text.replace(pin_line, ""), "agent-base"), exceptions_text),
                    [],
                )
                mismatched_exceptions = exceptions_text.replace(pin, f"{pin}.0")
                self.assertNotEqual(mismatched_exceptions, exceptions_text)
                self.assertNotEqual(
                    agent_base_exception_faults(instructions(text, "agent-base"), mismatched_exceptions),
                    [],
                )

    def test_the_docs_name_the_directory(self):
        self.assertIn(f"`{NOTICES_DIR}/<distribution>-<version>/`", DOCS_PAGE.read_text())


if __name__ == "__main__":
    unittest.main()

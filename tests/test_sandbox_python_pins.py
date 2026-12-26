"""The Python packages of the sandbox image have one home that Dependabot reads.

`deploy/sandbox/python/requirements.txt` holds the six packages, each at one
exact version. The image build installs that file with `--no-deps` and then
runs `pip check`, and `.github/dependabot.yml` names its directory in the `pip`
entry. Held here:

- the file has the six packages, each as `name==version`, and no other line
  that pip reads (a range, a seventh package or an include would change what
  the image holds, or what a proposal can change);
- its directory holds no other file that git tracks: the build mounts the
  directory, so another file there would build the install again when it
  changes;
- the Dockerfile installs packages one time, from the mounted file, with
  `--no-deps` and `pip check`, names no version of its own, and copies the
  file into no layer;
- the `pip` entry of Dependabot names the directory one time, and no manifest
  of another directory of that entry includes the file (two entries that reach
  one manifest open two pull requests for one change).

The check of the file and the check of the Dockerfile also run against changed
copies, and each copy must give the fault that it is made for, so a reader
that matches nothing cannot pass.

The limits: these tests read text. They do not run the build, and they do not
ask Dependabot. The include reader follows one include, not an include of an
include.

    python3 -m unittest discover -s tests -p test_sandbox_python_pins.py
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import unittest

import yaml
from test_image_python_notices import INSTALL as PACKAGE_COMMAND, instructions

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
PARENT_DIRECTORY = "deploy/sandbox"
DIRECTORY = f"{PARENT_DIRECTORY}/python"
REQUIREMENTS = f"{DIRECTORY}/requirements.txt"
DOCKERFILE = f"{PARENT_DIRECTORY}/Dockerfile"
DEPENDABOT = ".github/dependabot.yml"
#: The two packages that skill scripts import, and the four that requests needs.
PACKAGES = ("pyyaml", "requests", "urllib3", "certifi", "charset-normalizer", "idna")
PIN = re.compile(r"(?P<name>[a-z0-9][a-z0-9-]*)==(?P<version>[0-9][0-9a-z.]*)")
MOUNT = f"--mount=type=bind,source={DIRECTORY},target=/srv"
INSTALL = "python3 -m pip install --break-system-packages --no-cache-dir --no-deps -r /srv/requirements.txt && python3 -m pip check && "
#: Each command of the Dockerfile that installs or removes a Python package, in its order: the one install (python3-pip itself is removed via apt-get purge).
PACKAGE_COMMANDS = ["pip install"]
#: The version variables the Dockerfile had before the file: a name here again is a second home of a version.
OLD_ARG = re.compile(r"^ARG (?:PYYAML|REQUESTS|URLLIB3|CERTIFI|CHARSET_NORMALIZER|IDNA)_VERSION\b", re.MULTILINE)
#: A COPY or ADD whose source is the file, its directory or the directory above it.
COPIES_THE_FILE = re.compile(rf"^(?:COPY|ADD)\b.*\s{re.escape(PARENT_DIRECTORY)}(?:/python(?:/requirements\.txt)?)?/?\s")
#: How a requirements file names another one, with or without a space before the name.
INCLUDE = re.compile(r"^\s*(?:-r|--requirement|-c|--constraint)[ =]?\s*(\S+)")
PIP_ECOSYSTEM = "pip"
DEPENDABOT_DIRECTORY = "/" + DIRECTORY
#: The command that lists the files of the directory that git tracks, as paths from the repository root.
TRACKED_FILES = ("git", "ls-files", "--", DIRECTORY)

NOT_ONE_PIN = "is not one package at one exact version"
OTHER_PACKAGES = "the packages are"
NO_MOUNT = "the RUN does not mount the directory of the file on /srv"
NO_INSTALL = "the RUN does not install the mounted file with --no-deps and then run pip check"
OTHER_COMMANDS = "the Dockerfile installs or removes packages with"
OWN_VERSION = "the RUN names a version beside the file"
ARG_VERSION = "an ARG holds a version of one of the six packages"
COPY_OF_THE_FILE = "a COPY puts the file into a layer"


def requirement_lines(text: str) -> list[str]:
    """The lines of a requirements file that pip reads: not blank, not a comment."""
    return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def file_faults(text: str) -> list[str]:
    """What is wrong with the requirements file."""
    found = []
    names = []
    for line in requirement_lines(text):
        match = PIN.fullmatch(line)
        if match is None:
            found.append(f"`{line}` {NOT_ONE_PIN}")
        else:
            names.append(match["name"])
    if sorted(names) != sorted(PACKAGES):
        found.append(f"{OTHER_PACKAGES} {sorted(names)}, expected {sorted(PACKAGES)}")
    return found


def dockerfile_faults(text: str) -> list[str]:
    """What is wrong with how the Dockerfile installs the file."""
    found = []
    lines = instructions(text)
    commands = [match.group(0) for line in lines for match in PACKAGE_COMMAND.finditer(line)]
    if commands != PACKAGE_COMMANDS:
        found.append(f"{OTHER_COMMANDS} {commands}, expected {PACKAGE_COMMANDS}")
    runs = [line for line in lines if INSTALL in line]
    if len(runs) != 1:
        found.append(NO_INSTALL)
    for run in runs:
        if MOUNT not in run:
            found.append(NO_MOUNT)
        if "==" in run:
            found.append(OWN_VERSION)
    if OLD_ARG.search(text):
        found.append(ARG_VERSION)
    if any(COPIES_THE_FILE.search(line) for line in lines):
        found.append(COPY_OF_THE_FILE)
    return found


def pip_directories(config: dict) -> list[str]:
    """The directories of each `pip` entry of the Dependabot configuration, in one list."""
    found = []
    for entry in config["updates"]:
        if entry["package-ecosystem"] == PIP_ECOSYSTEM:
            found.extend(entry.get("directories") or [entry["directory"]])
    return found


def includes_of(directory: pathlib.Path) -> list[pathlib.Path]:
    """The files that the requirements files of one directory include, as paths."""
    found = []
    for manifest in sorted([*directory.glob("*.txt"), *directory.glob("*.in")]):
        for line in manifest.read_text(encoding="utf-8").splitlines():
            match = INCLUDE.match(line)
            if match:
                found.append((manifest.parent / match[1]).resolve())
    return found


class SandboxPythonPinsTest(unittest.TestCase):
    def test_the_file_holds_the_six_packages_each_at_one_exact_version(self):
        text = (REPO_ROOT / REQUIREMENTS).read_text(encoding="utf-8")
        self.assertEqual(file_faults(text), [])
        broken = {
            "a range": (text.replace("requests==", "requests>="), NOT_ONE_PIN),
            "a seventh package": (text + "six==1.17.0\n", OTHER_PACKAGES),
            "a package less": ("\n".join(line for line in text.splitlines() if not line.startswith("idna==")) + "\n", OTHER_PACKAGES),
            "a package two times": (text + next(line for line in text.splitlines() if line.startswith("idna==")) + "\n", OTHER_PACKAGES),
            "an include": (text + "-r more.txt\n", NOT_ONE_PIN),
            "a line with no version": (text.replace("pyyaml==", "pyyaml #"), NOT_ONE_PIN),
        }
        for name, (changed, fault) in broken.items():
            with self.subTest(name):
                self.assertNotEqual(changed, text)
                self.assertTrue([found for found in file_faults(changed) if fault in found], f"the copy does not give the fault: {fault}")

    def test_the_directory_holds_the_file_only(self):
        # The files that git tracks: a file that a person left in the directory and did not commit is no fault of the commit.
        tracked = subprocess.run(TRACKED_FILES, cwd=REPO_ROOT, check=True, capture_output=True, text=True).stdout.split()
        self.assertEqual(tracked, [REQUIREMENTS], "the build mounts this directory: another file here builds the install again")

    def test_the_image_installs_the_file_and_names_no_version_of_its_own(self):
        text = (REPO_ROOT / DOCKERFILE).read_text(encoding="utf-8")
        self.assertEqual(dockerfile_faults(text), [])
        install_line = "    python3 -m pip install --break-system-packages --no-cache-dir --no-deps -r /srv/requirements.txt && \\\n"
        mount_line = f"    {MOUNT} \\\n"
        check_line = "    python3 -m pip check && \\\n"
        import_line = "    python3 -c 'import yaml, requests' && \\\n"
        for line in (install_line, mount_line, check_line, import_line):
            self.assertIn(line, text)
        broken = {
            "no mount of the directory": (text.replace(mount_line, ""), NO_MOUNT),
            "an install with dependencies": (text.replace(" --no-deps", ""), NO_INSTALL),
            "no pip check": (text.replace(check_line, ""), NO_INSTALL),
            "a version beside the file": (text.replace(import_line, "    echo six==1.17.0 && \\\n" + import_line), OWN_VERSION),
            "a second install in the same RUN": (text.replace(check_line, check_line + "    pip install six && \\\n"), OTHER_COMMANDS),
            "a second install with another spelling": (text + "RUN pip3 -q install more\n", OTHER_COMMANDS),
            "an ARG with a version": (text + "ARG REQUESTS_VERSION=2.34.2\n", ARG_VERSION),
            "a COPY of the file": (text + f"COPY {REQUIREMENTS} /tmp/requirements.txt\n", COPY_OF_THE_FILE),
            "a COPY of the directory above the file": (text + f"COPY {PARENT_DIRECTORY}/ /opt/sandbox/\n", COPY_OF_THE_FILE),
        }
        for name, (changed, fault) in broken.items():
            with self.subTest(name):
                self.assertNotEqual(changed, text)
                self.assertIn(fault, " | ".join(dockerfile_faults(changed)), "the copy does not give the fault that it is made for")

    def test_dependabot_reads_the_directory_and_no_other_directory_reaches_the_file(self):
        config = yaml.safe_load((REPO_ROOT / DEPENDABOT).read_text(encoding="utf-8"))
        directories = pip_directories(config)
        self.assertEqual(directories.count(DEPENDABOT_DIRECTORY), 1, "the pip entry of Dependabot does not name the directory one time")
        target = (REPO_ROOT / REQUIREMENTS).resolve()
        for directory in directories:
            if directory == DEPENDABOT_DIRECTORY:
                continue
            with self.subTest(directory):
                self.assertNotIn(target, includes_of(REPO_ROOT / directory.lstrip("/")), "a manifest of this directory includes the file")

    def test_the_include_reader_sees_an_include(self):
        self.assertEqual(INCLUDE.match("-r admin_console/requirements.txt")[1], "admin_console/requirements.txt")
        self.assertEqual(INCLUDE.match("-rother.txt")[1], "other.txt")
        self.assertEqual(INCLUDE.match("--requirement=other.txt")[1], "other.txt")
        self.assertEqual(INCLUDE.match("  -c constraints.txt")[1], "constraints.txt")
        self.assertIsNone(INCLUDE.match("requests==2.34.2"))
        self.assertIn(
            (REPO_ROOT / "admin_console/requirements.txt").resolve(),
            includes_of(REPO_ROOT),
            "the reader does not find the include of requirements-test.txt",
        )


if __name__ == "__main__":
    unittest.main()

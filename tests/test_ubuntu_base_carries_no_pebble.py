"""Each image built on the Ubuntu base removes the base's pebble binary and guards the removal.

The Ubuntu base image carries /usr/bin/pebble, a Go binary that no package owns and that
no image of this repository starts. A scan reports the findings of its Go standard library
for each image that keeps it. So each Dockerfile with a stage on the Ubuntu base removes
the binary and its state directory in that stage's first apt RUN. The build fails first if
a package owns the file (a file removal does not take a package out of dpkg's database), and
after the removal if a `pebble` is still on PATH.

The Dockerfiles are found, not listed: one reader gives the instructions of a Dockerfile as
the builder reads them (continued lines joined, indentation and comment lines dropped), each
FROM is resolved through the ARG defaults before the first FROM, and a stage is on the Ubuntu
base when the repository of its image is `ubuntu`. A new Dockerfile whose base resolves to that repository fails this
test until it has the removal. A base that only a build argument on the command line names
is not found. The check for `;` and a lone `&` reads the RUN up to `apt-get update`: after it,
the Dockerfiles have `;` inside `if` and `case` blocks, which the check cannot tell from one
that ends the chain. Each check
also runs against changed copies that break it, so a matcher that reads nothing cannot pass.
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
UBUNTU_REPOSITORY = "ubuntu"
REGISTRY_PREFIXES = ("docker.io/library/", "docker.io/", "library/")
QUOTES = "\"'"
KNOWN_UBUNTU_DOCKERFILES = frozenset(
    {
        "a2a/Dockerfile.worker",
        "deploy/docker/Dockerfile",
        "deploy/sandbox/Dockerfile",
        "examples/inference-replay/replay-proxy/Dockerfile",
    }
)
DOCKERFILE_GLOBS = ("Dockerfile", "Dockerfile.*", "*.Dockerfile")
GUARD_OWNER = "! dpkg -S /usr/bin/pebble >/dev/null 2>&1"
REMOVE_BINARY = "rm -f /usr/bin/pebble"
REMOVE_STATE = "rm -rf /var/lib/pebble"
GUARD_PATH = "! command -v pebble"
STEPS = (GUARD_OWNER, REMOVE_BINARY, REMOVE_STATE, GUARD_PATH)
APT_UPDATE = "apt-get update"
NO_OP = "true"
CHAIN = "&&"
OR_ELSE = "||"
FROM = "FROM"
ARG = "ARG"
RUN = "RUN"
FLAG_PREFIX = "--"
COMMENT = "#"
SEMICOLON = ";"
# A lone `&` that starts a background command; not `&&`, and not the `&` of `2>&1`.
BACKGROUND_RE = re.compile(r"(?<![&>])&(?!&)")
RUN_RE = re.compile(r"^RUN (?:.*\\\n)*.*$", re.MULTILINE)
ARG_PAIR_RE = re.compile(r"(\w+)=(\S*)")
VARIABLE_RE = re.compile(r"\$\{(\w+)(?:(:?)([-+])([^}]*))?\}|\$(\w+)")
IF_SET = "+"
CONTINUATION = "\\"
NOT_FOUND = -1


def _dockerfiles() -> list[str]:
    """Each tracked Dockerfile of the repository, as a path from its root."""
    listed = subprocess.run(
        ["git", "ls-files", "--", *DOCKERFILE_GLOBS, *(f"**/{g}" for g in DOCKERFILE_GLOBS)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    return sorted(set(listed))


def _instructions(text: str) -> list[tuple[str, str]]:
    """The instructions of a Dockerfile in order, as (keyword, arguments) pairs.

    As the builder reads them: a continued line joins the next one, and indentation,
    blank lines and comment lines are dropped, inside a continued instruction too.
    """
    instructions = []
    pending: list[str] = []
    lines = text.splitlines()
    for number, raw in enumerate(lines, start=1):
        line = raw.strip()
        if not line or line.startswith(COMMENT):
            continue
        continued = line.endswith(CONTINUATION)
        pending.append(line[: -len(CONTINUATION)] if continued else line)
        if continued and number < len(lines):
            continue
        keyword, _, arguments = re.sub(r"\s+", " ", " ".join(pending)).strip().partition(" ")
        instructions.append((keyword.upper(), arguments.strip()))
        pending = []
    return instructions


def _expand(match: re.Match, defaults: dict[str, str]) -> str:
    """One variable of a FROM, as Docker expands it from the ARG defaults."""
    value = defaults.get(match.group(1) or match.group(5))
    # With a colon the test is "set and not empty"; with no colon it is "set".
    present = bool(value) if match.group(2) else value is not None
    if match.group(3) == IF_SET:
        return match.group(4) if present else ""
    return (value or "") if present or not match.group(3) else match.group(4)


def _repository(image: str, defaults: dict[str, str]) -> str:
    """The repository of a FROM image: ARG defaults filled in, quotes, registry, tag and digest dropped."""
    resolved = VARIABLE_RE.sub(lambda match: _expand(match, defaults), image).strip(QUOTES)
    for prefix in REGISTRY_PREFIXES:
        if resolved.startswith(prefix):
            resolved = resolved[len(prefix) :]
            break
    return resolved.split("@")[0].split(":")[0]


def _ubuntu_stages(text: str) -> list[list[str]]:
    """The RUN commands of each stage whose FROM resolves to the Ubuntu base."""
    defaults: dict[str, str] = {}
    stages: list[list[str]] = []
    in_ubuntu_stage = False
    seen_from = False
    for keyword, arguments in _instructions(text):
        if keyword == ARG and not seen_from:
            # Docker resolves a FROM only with the ARG lines before the first FROM.
            defaults.update(
                (name, value.strip(QUOTES)) for name, value in ARG_PAIR_RE.findall(arguments)
            )
        elif keyword == FROM:
            seen_from = True
            image = next(
                (word for word in arguments.split() if not word.startswith(FLAG_PREFIX)), ""
            )
            in_ubuntu_stage = _repository(image, defaults) == UBUNTU_REPOSITORY
            if in_ubuntu_stage:
                stages.append([])
        elif keyword == RUN and in_ubuntu_stage:
            stages[-1].append(arguments)
    return stages


def _in_removal_run(text: str, change) -> str:
    """The text with change applied to each RUN that has the removal, and to nothing else."""
    return RUN_RE.sub(
        lambda match: change(match.group(0)) if REMOVE_BINARY in match.group(0) else match.group(0),
        text,
    )


def _pebble_problems(text: str) -> list[str]:
    """What is wrong with the pebble removal of a Dockerfile; empty when each Ubuntu stage has it."""
    stages = _ubuntu_stages(text)
    if not stages:
        return ["no stage is on the Ubuntu base"]
    problems: list[str] = []
    for runs in stages:
        apt_runs = [run for run in runs if APT_UPDATE in run]
        if not apt_runs:
            problems.append("no RUN of the Ubuntu stage invokes apt-get update")
            continue
        first = apt_runs[0]
        update_at = first.find(APT_UPDATE)
        positions = [first.find(step) for step in STEPS]
        for step, at in zip(STEPS, positions):
            if at == NOT_FOUND:
                problems.append(f"the first apt RUN of the Ubuntu stage has no `{step}`")
        if NOT_FOUND in positions:
            continue
        if positions != sorted(positions) or positions[-1] > update_at:
            problems.append("the owner guard, the removals and the PATH guard must come in order before apt-get update")
            continue
        if OR_ELSE in first:
            problems.append("the RUN must have no ||, which lets a failed guard pass")
        joints = [
            first[at + len(step) : following].strip()
            for step, at, following in zip(STEPS, positions, [*positions[1:], NOT_FOUND])
        ]
        joints[-1] = first[positions[-1] + len(STEPS[-1]) :].strip()[: len(CHAIN)]
        if any(joint != CHAIN for joint in joints):
            problems.append("each removal and guard must chain into the next command with && alone")
        up_to_update = first[positions[-1] + len(STEPS[-1]) : update_at]
        if SEMICOLON in up_to_update or BACKGROUND_RE.search(up_to_update):
            problems.append("no ; and no lone & from the PATH guard to apt-get update, which let a failed guard pass")
    return problems


class UbuntuBaseCarriesNoPebbleTest(unittest.TestCase):
    def test_the_dockerfiles_on_the_ubuntu_base_are_the_known_ones(self) -> None:
        found = {
            path
            for path in _dockerfiles()
            if _ubuntu_stages((REPO_ROOT / path).read_text(encoding="utf-8"))
        }
        self.assertEqual(found, set(KNOWN_UBUNTU_DOCKERFILES))

    def test_every_ubuntu_stage_removes_pebble_and_guards_it(self) -> None:
        for path in _dockerfiles():
            text = (REPO_ROOT / path).read_text(encoding="utf-8")
            if not _ubuntu_stages(text):
                continue
            with self.subTest(dockerfile=path):
                self.assertEqual(_pebble_problems(text), [])

    def test_changed_copies_fail_the_check(self) -> None:
        all_steps_re = re.compile(
            r"[\s\\]*&&[\s\\]*".join(re.escape(step) for step in STEPS)
        )
        for path in sorted(KNOWN_UBUNTU_DOCKERFILES):
            text = (REPO_ROOT / path).read_text(encoding="utf-8")
            block = all_steps_re.search(text)
            self.assertIsNotNone(block, path)
            steps_text = block.group(0)
            broken = {
                f"no `{step}`": (text.replace(step, NO_OP), f"has no `{step}`") for step in STEPS
            }
            broken["one step joined with a semicolon"] = (
                text.replace(REMOVE_STATE, REMOVE_STATE + " ; " + NO_OP),
                "with && alone",
            )
            broken["the steps with no && between them"] = (
                text.replace(steps_text, " ".join(STEPS)),
                "with && alone",
            )
            broken["the steps joined with a single &"] = (
                text.replace(steps_text, " & ".join(STEPS)),
                "with && alone",
            )
            broken["the last step not chained into the next command"] = (
                text.replace(GUARD_PATH, GUARD_PATH + " ; " + NO_OP + " "),
                "with && alone",
            )
            broken["a semicolon after the command that follows the last step"] = (
                _in_removal_run(
                    text, lambda run: run.replace(APT_UPDATE, NO_OP + " ; " + APT_UPDATE, 1)
                ),
                "no ; and no lone &",
            )
            broken["a lone & after the command that follows the last step"] = (
                _in_removal_run(
                    text, lambda run: run.replace(APT_UPDATE, NO_OP + " & " + APT_UPDATE, 1)
                ),
                "no ; and no lone &",
            )
            broken["a failed guard let through"] = (
                _in_removal_run(
                    text, lambda run: run.replace(APT_UPDATE, APT_UPDATE + " || " + NO_OP, 1)
                ),
                "no ||",
            )
            broken["the steps after apt-get update"] = (
                _in_removal_run(
                    text,
                    lambda run: run.replace(steps_text, NO_OP).replace(
                        APT_UPDATE, APT_UPDATE + " && " + " && ".join(STEPS), 1
                    ),
                ),
                "in order before apt-get update",
            )
            broken["the PATH guard before the removal"] = (
                text.replace(REMOVE_BINARY, "\0").replace(GUARD_PATH, REMOVE_BINARY).replace("\0", GUARD_PATH),
                "in order before apt-get update",
            )
            broken["the steps in a comment line of the RUN"] = (
                text.replace(steps_text, NO_OP + " && \\\n    # " + " && ".join(STEPS) + "\n    " + NO_OP),
                "has no `",
            )
            for case, (mutated, reason) in broken.items():
                with self.subTest(dockerfile=path, case=case):
                    self.assertNotEqual(mutated, text)
                    problems = _pebble_problems(mutated)
                    self.assertTrue(
                        any(reason in problem for problem in problems), (reason, problems)
                    )

    def test_each_spelling_of_the_ubuntu_base_is_found(self) -> None:
        pin = "resolute@sha256:" + "0" * 64
        spellings = {
            "braces": "ARG UBUNTU_IMAGE=ubuntu\nARG UBUNTU_VERSION=%s\nFROM ${UBUNTU_IMAGE}:${UBUNTU_VERSION}\n" % pin,
            "no braces": "ARG UBUNTU_IMAGE=ubuntu\nARG UBUNTU_VERSION=%s\nFROM $UBUNTU_IMAGE:$UBUNTU_VERSION\n" % pin,
            "quoted": 'ARG UBUNTU_IMAGE=ubuntu\nARG UBUNTU_VERSION=%s\nFROM "${UBUNTU_IMAGE}:${UBUNTU_VERSION}"\n' % pin,
            "literal": "FROM ubuntu:%s AS runtime\n" % pin,
            "literal with a registry": "FROM docker.io/library/ubuntu:%s\n" % pin,
            "one argument": "ARG BASE=ubuntu:%s\nFROM ${BASE}\n" % pin,
            "an argument that a later stage sets again": "ARG BASE=ubuntu:%s\nFROM ${BASE} AS a\nARG BASE=alpine:3.25\n" % pin,
            "a lowercase arg": "arg UBUNTU_IMAGE=ubuntu\nARG UBUNTU_VERSION=%s\nFROM ${UBUNTU_IMAGE}:${UBUNTU_VERSION}\n" % pin,
            "two arguments on one line": "ARG UBUNTU_IMAGE=ubuntu UBUNTU_VERSION=%s\nFROM ${UBUNTU_IMAGE}:${UBUNTU_VERSION}\n" % pin,
            "a default in the FROM": "FROM ${UBUNTU_IMAGE:-ubuntu}:${UBUNTU_VERSION:-%s}\n" % pin,
            "a default in the FROM, argument with no value": "ARG UBUNTU_IMAGE\nFROM ${UBUNTU_IMAGE:-ubuntu}:%s\n" % pin,
            "text for a set argument, argument not set": "ARG MIRROR\nFROM ${MIRROR:+registry.example/mirror/}ubuntu:%s\n" % pin,
            "text for a set argument, argument set": "ARG USE_UBUNTU=1\nFROM ${USE_UBUNTU:+ubuntu:%s}\n" % pin,
            "text for a set argument, no colon, empty value": "ARG USE_UBUNTU=\nFROM ${USE_UBUNTU+ubuntu}:%s\n" % pin,
            "a continued ARG line": "ARG OTHER=1 \\\n    UBUNTU_IMAGE=ubuntu\nFROM ${UBUNTU_IMAGE}:%s\n" % pin,
            "indented instructions": "  ARG UBUNTU_IMAGE=ubuntu\n  FROM ${UBUNTU_IMAGE}:%s\n" % pin,
            "a continued FROM": "FROM \\\n    ubuntu:%s\n" % pin,
            "a platform flag": "FROM --platform=linux/amd64 ubuntu:%s AS runtime\n" % pin,
            "a mirror default": "ARG UBUNTU_IMAGE=docker.io/library/ubuntu\nARG UBUNTU_VERSION=%s\nFROM ${UBUNTU_IMAGE}:${UBUNTU_VERSION}\n" % pin,
        }
        for case, text in spellings.items():
            with self.subTest(case=case):
                self.assertEqual(len(_ubuntu_stages(text)), 1)
                self.assertNotEqual(_pebble_problems(text), [])
        for case, text in {
            "another image": "FROM debian:trixie-slim\n",
            "a stage name": "FROM ubuntu:%s AS base\nFROM base\n" % pin,
        }.items():
            with self.subTest(case=case):
                self.assertEqual(len(_ubuntu_stages(text)), 1 if case == "a stage name" else 0)

    def test_a_dockerfile_with_no_ubuntu_stage_is_a_problem_when_checked(self) -> None:
        self.assertEqual(
            _pebble_problems("FROM scratch\nRUN apt-get update\n"),
            ["no stage is on the Ubuntu base"],
        )


if __name__ == "__main__":
    unittest.main()

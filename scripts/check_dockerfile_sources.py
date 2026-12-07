#!/usr/bin/env python3
"""Check that each tracked Dockerfile takes its images and its downloads from a checked source.

The check reads each Dockerfile that git tracks (a file named `Dockerfile` or
`Dockerfile.<name>`; a `.dockerignore` file is not one) and fails on:

1. a `FROM` whose image is not approved. Approved is: `scratch`, a stage that
   an earlier `FROM ... AS <name>` of the same file defines, or the repository
   and the pin of a `build-time` entry of images.json. `${NAME}` and `$NAME`
   resolve from the `ARG NAME=default` lines above the first `FROM`. A tag
   variable with no default passes on the repository alone when it is the
   `tagFrom` key of that entry (the build gives that tag from the `tagFrom`
   file);
2. a `COPY --from=<x>` or a `RUN --mount=...,from=<x>` where `<x>` is not a
   stage of the file, not a stage index and not an approved image;
3. an `ADD` with an `http://` or `https://` source;
4. a `curl -o <file>` (`--output`) or a `wget -O <file>` (`--output-document`)
   in a `RUN`, when no `sha256sum -c` (`--check`) line after it in the same
   `RUN` names that file.

images.json is the list of approved base images: to approve a new one, add a
`build-time` entry there. EXCEPTIONS holds the lines of today that the check
lets pass, each with its reason. An exception that excuses no line is a fault.

The limits of the check:

- It reads the text of a Dockerfile only. It does not read a script that a
  Dockerfile copies and runs.
- It does not cover a package install (apt, pip, npm) or a `git clone`.
- It sees a download only in the forms of point 4. It does not see a download
  that goes to a pipe or a redirect, `curl -O`, or `wget` with no `-O`.
- It does not read an `ONBUILD` instruction, a `RUN` in the JSON form, or a
  `# syntax=` line.
- It keeps the set of base images from growing. It does not judge a base image
  of today.

Run: python3 scripts/check_dockerfile_sources.py [--root DIR]
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import subprocess
import sys
import typing
from pathlib import Path

INVENTORY = "images.json"
# The entries of the inventory that are base images of a build.
APPROVED_ORIGIN = "build-time"
# A Dockerfile is a file with this base name, or with this name and a `.<name>` end.
DOCKERFILE_NAME = "Dockerfile"
# The end of the name of a `.dockerignore` file of a Dockerfile: not a Dockerfile.
IGNORE_FILE_SUFFIX = ".dockerignore"
# What ends each name in the output of `git ls-files -z`.
GIT_NAME_END = "\0"
# A Docker Hub repository has these spellings; hack/check-image-inventory.sh
# removes the same prefixes before it compares (its `normalise`).
DOCKER_HUB_PREFIXES = ("docker.io/library/", "docker.io/")
# The image name that is no image: an empty stage.
SCRATCH = "scratch"
# The instructions that the check reads.
FROM, ARG, COPY, RUN, ADD = "FROM", "ARG", "COPY", "RUN", "ADD"
# The word between the image and the stage name of a `FROM`.
STAGE_NAME_WORD = "AS"
COMMENT = "#"
# A source line that ends with this goes on in the next line.
CONTINUATION = "\\"
# The instructions that can have a heredoc, and a heredoc start: `<<WORD`,
# `<<-WORD` or `<<"WORD"` as one shell word. The lines up to a line `WORD` are
# the body of the instruction and not instructions of their own.
HEREDOC_KEYWORDS = (RUN, COPY, ADD)
HEREDOC_RE = re.compile(r"(?<!\S)\d*<<(?P<dash>-?)(?P<quote>['\"]?)(?P<word>[^\s'\"<]+)(?P=quote)(?!\S)")
# `${NAME}` or `$NAME`. A form with a default (`${NAME:-x}`) does not resolve.
VARIABLE_RE = re.compile(r"\$\{(\w+)\}|\$(\w+)")
# The quotes that can stand around the default of an `ARG`.
QUOTES = "\"'"
OPTION_PREFIX = "--"
COPY_FROM_OPTION = "--from="
MOUNT_OPTION = "--mount="
# The key of the image or stage in the comma list of a `--mount` option.
MOUNT_FROM_KEY = "from"
URL_RE = re.compile(r"https?://", re.IGNORECASE)
# The parts of a shell text: `&&`, `||`, `;`, `|`, a bracket, a backtick, a line
# end, or a word. A quote counts as a space, so a command in `sh -c "..."` is
# read too and a file name has no quotes.
SHELL_TOKEN_RE = re.compile(r"&&|\|\||[;|()`\n]|(?:[^\s'\";|()`&]|&(?!&))+")
STATEMENT_ENDS = ("&&", "||", ";", "\n")
# What ends the arguments of one command in a statement.
COMMAND_ENDS = ("|", "(", ")", "`")
# For each download tool: the short option that names the output file (alone,
# in a group such as `-fsSLo`, or with the file attached), and the long option.
OUTPUT_OPTIONS = {
    "curl": (re.compile(r"-(?!-)[^o]*o(?P<file>.*)"), "--output"),
    "wget": (re.compile(r"-(?!-)[^O]*O(?P<file>.*)"), "--output-document"),
}
# The output name that is the standard output and no file.
STDOUT = "-"
CHECKSUM_TOOL = "sha256sum"
CHECKSUM_OPTIONS = ("-c", "--check")


class LineException(typing.NamedTuple):
    """One line that the check lets pass."""

    path: str  # the Dockerfile, from the root of the repository
    line_text: str  # a text that the line holds: it finds the line by content, not by number
    reason: str


# The lines of the tree that the check lets pass. The text of a `FROM` stops
# before the tag, because another owner moves that tag.
EXCEPTIONS = (
    LineException(
        "tests/e2e/operator/templates/plugin_src/Dockerfile",
        "FROM alpine:",
        "An e2e fixture. The `docker` entry of .github/dependabot.yml owns its pin.",
    ),
    LineException(
        "third_party/google-skills/gke-app-onboarding/assets/Dockerfile",
        "FROM node:",
        "The upstream copy of a skill. This repository does not edit it and does not build it.",
    ),
    LineException(
        "deploy/docker/Dockerfile",
        "-o /usr/share/keyrings/cloud.google.asc",
        "The apt signing key of the Google Cloud package repository: a key and not a binary. "
        "apt checks the packages against it.",
    ),
)


class Instruction(typing.NamedTuple):
    """One instruction of a Dockerfile, with its continuation lines and its heredoc bodies."""

    keyword: str  # in upper case
    text: str  # the whole instruction, the keyword included
    line_starts: tuple  # (offset in `text`, line number) for each source line
    open_heredoc: str  # the end word of a heredoc that has no end line, else ""

    @property
    def line(self):
        return self.line_starts[0][1]

    def line_at(self, offset):
        """The number of the source line that holds `offset` of the text."""
        return max(start for start in self.line_starts if start[0] <= offset)[1]


def normalise(repository):
    """The repository with no Docker Hub prefix, so that `golang` and `docker.io/library/golang` agree."""
    for prefix in DOCKER_HUB_PREFIXES:
        repository = repository.removeprefix(prefix)
    return repository


def load_approved(root):
    """The approved base images: for each normalised repository of a `build-time` entry,
    a list of (pin, `tagFrom` key or None)."""
    approved = {}
    for image in json.loads((root / INVENTORY).read_text(encoding="utf-8"))["images"]:
        if image["origin"] != APPROVED_ORIGIN:
            continue
        if "tagFrom" in image:
            key = image["tagFrom"]["key"]
            lines = (root / image["tagFrom"]["file"]).read_text(encoding="utf-8").splitlines()
            pin = next((line.split("=", 1)[1] for line in lines if line.startswith(f"{key}=")), "")
        else:
            key, pin = None, image["tag"]
        approved.setdefault(normalise(image["repository"]), []).append((pin, key))
    return approved


def is_dockerfile(name):
    base = name.rpartition("/")[2]
    return (base == DOCKERFILE_NAME or base.startswith(f"{DOCKERFILE_NAME}.")) and not base.endswith(IGNORE_FILE_SUFFIX)


def tracked_dockerfiles(root, run=subprocess.run):
    """The Dockerfiles that git tracks under `root`, sorted. `run` is the test seam."""
    result = run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, text=True, check=True)
    return sorted(name for name in result.stdout.split(GIT_NAME_END) if is_dockerfile(name))


def read_instructions(text):
    """The instructions of a Dockerfile text. As Docker does, a line that ends with `\\`
    goes on in the next line, and a comment line or an empty line in between is dropped."""
    lines = text.splitlines()
    instructions = []
    index = 0
    while index < len(lines):
        if not lines[index].strip() or lines[index].lstrip().startswith(COMMENT):
            index += 1
            continue
        joined, starts, open_heredoc = "", [], ""
        while index < len(lines):
            line = lines[index].strip()
            index += 1
            if joined and (not line or line.startswith(COMMENT)):
                continue
            starts.append((len(joined), index))
            if not line.endswith(CONTINUATION):
                joined += line
                break
            joined += line[: -len(CONTINUATION)] + " "
        keyword = joined.split(None, 1)[0].upper()
        # `finditer` reads the instruction line only: `joined` gets a new value for each body line.
        for marker in HEREDOC_RE.finditer(joined) if keyword in HEREDOC_KEYWORDS else ():
            open_heredoc = marker["word"]
            while open_heredoc and index < len(lines):
                line = lines[index]
                index += 1
                if (line.lstrip("\t") if marker["dash"] else line) == open_heredoc:
                    open_heredoc = ""
                else:
                    starts.append((len(joined) + 1, index))
                    joined += "\n" + line
        instructions.append(Instruction(keyword, joined, tuple(starts), open_heredoc))
    return instructions


def from_parts(instruction):
    """(image, stage name or "") of a `FROM`. An option such as `--platform=...` is dropped."""
    words = [word for word in instruction.text.split()[1:] if not word.startswith(OPTION_PREFIX)]
    image, *rest = words or [""]
    has_name = len(rest) > 1 and rest[0].upper() == STAGE_NAME_WORD
    return image, (rest[1].lower() if has_name else "")


def split_reference(reference):
    """(repository, pin) of an image reference. The pin holds the tag and the digest
    (`tag@sha256:...`), the form of images.json. A colon before the last `/` is a registry port."""
    name, at, digest = reference.partition("@")
    head, slash, last = name.rpartition("/")
    last_name, _, tag = last.partition(":")
    return head + slash + last_name, tag + at + digest


def image_fault(image, args, stages, approved):
    """Why `image` is not approved, or None when it is: `scratch`, one of `stages`, or the
    repository and the pin of an approved entry. `args` are the ARG defaults that resolve its variables."""
    resolved = VARIABLE_RE.sub(lambda match: args.get(match[1] or match[2], match[0]), image)
    if resolved == SCRATCH or resolved.lower() in stages:
        return None
    repository, pin = split_reference(resolved)
    entries = approved.get(normalise(repository), [])
    for entry_pin, tag_key in entries:
        # A tag variable is still in the pin only when no ARG gave it a default.
        if (pin and pin == entry_pin) or (tag_key and pin in (f"${{{tag_key}}}", f"${tag_key}")):
            return None
    if not entries:
        return (
            f"the image `{image}` is not approved: the repository `{repository}` is not a `{APPROVED_ORIGIN}` "
            f"entry of {INVENTORY}. To approve a new base image, add a `{APPROVED_ORIGIN}` entry there."
        )
    wanted = " or ".join(f"`{entry_pin}`" for entry_pin, _ in entries)
    return (
        f"the image `{image}` is not approved: its pin `{pin}` is not the pin of `{repository}` "
        f"in {INVENTORY} ({wanted})."
    )


def mount_sources(options):
    """The `from=` values of the `--mount` options of a `RUN`."""
    sources = []
    for option in options:
        if option.startswith(MOUNT_OPTION):
            fields = (field.partition("=") for field in option[len(MOUNT_OPTION) :].split(","))
            sources += [value for key, _, value in fields if key == MOUNT_FROM_KEY]
    return sources


def shell_statements(text):
    """The statements of a shell text, each a list of (offset, word)."""
    # A line of a heredoc body that ends with `\` goes on in the next line. Two
    # spaces have the same length, so each offset stays true.
    text = text.replace(CONTINUATION + "\n", "  ")
    statements = [[]]
    for match in SHELL_TOKEN_RE.finditer(text):
        if match.group() in STATEMENT_ENDS:
            statements.append([])
        else:
            statements[-1].append((match.start(), match.group()))
    return statements


def command_arguments(statement, index):
    """The words after word `index` of a statement, up to the end of that command."""
    words = (word for _, word in statement[index + 1 :])
    return list(itertools.takewhile(lambda word: word not in COMMAND_ENDS, words))


def written_files(tool, arguments):
    """The files that a `curl` or `wget` call writes through its output option."""
    short_option, long_option = OUTPUT_OPTIONS[tool]
    files = []
    for index, argument in enumerate(arguments):
        short = short_option.fullmatch(argument)
        if argument.startswith(f"{long_option}="):
            files.append(argument.split("=", 1)[1])
        elif short and short["file"]:
            files.append(short["file"])
        elif short or argument == long_option:
            files += arguments[index + 1 : index + 2]
    return [name for name in files if name != STDOUT]


def download_faults(text):
    """(offset, reason) for each `curl` or `wget` call of a `RUN` text that writes a file,
    when no `sha256sum -c` statement after the call names that file."""
    statements = shell_statements(text)
    # (offset, words of the statement) for each statement with a `sha256sum -c` command.
    checksum_lines = [
        (offset, {other for _, other in statement})
        for statement in statements
        for index, (offset, word) in enumerate(statement)
        if word.rpartition("/")[2] == CHECKSUM_TOOL
        and set(CHECKSUM_OPTIONS) & set(command_arguments(statement, index))
    ]
    faults = []
    for statement in statements:
        for index, (offset, word) in enumerate(statement):
            tool = word.rpartition("/")[2]
            if tool not in OUTPUT_OPTIONS:
                continue
            for name in written_files(tool, command_arguments(statement, index)):
                if not any(start > offset and name in words for start, words in checksum_lines):
                    faults.append(
                        (
                            offset,
                            f"`{tool}` writes `{name}`, and no `{CHECKSUM_TOOL} {CHECKSUM_OPTIONS[0]}` line after it "
                            f"in the same {RUN} names that file.",
                        )
                    )
    return faults


def check_file(text, approved):
    """The faults of one Dockerfile text, as (line number, reason)."""
    instructions = read_instructions(text)
    all_stages = {from_parts(instruction)[1] for instruction in instructions if instruction.keyword == FROM} - {""}
    faults = []
    # The ARG defaults above the first FROM resolve a FROM. In a stage, a
    # variable resolves from the ARG lines of that stage: `ARG NAME=default`, or
    # `ARG NAME` for the default from above the first FROM.
    global_args = {}
    args = global_args
    earlier_stages = set()
    for instruction in instructions:
        words = instruction.text.split()[1:]
        options = list(itertools.takewhile(lambda word: word.startswith(OPTION_PREFIX), words))
        sources = []
        if instruction.open_heredoc:
            faults.append(
                (
                    instruction.line,
                    f"the heredoc `{instruction.open_heredoc}` has no end line, so the check cannot read the "
                    "lines after it.",
                )
            )
        if instruction.keyword == ARG:
            for word in words:
                name, has_default, default = word.partition("=")
                if has_default:
                    args[name] = default.strip(QUOTES)
                elif name in global_args:
                    args[name] = global_args[name]
        elif instruction.keyword == FROM:
            image, stage = from_parts(instruction)
            reason = image_fault(image, global_args, earlier_stages, approved)
            if reason:
                faults.append((instruction.line, reason))
            if stage:
                earlier_stages.add(stage)
            args = {}
        elif instruction.keyword == COPY:
            sources = [option[len(COPY_FROM_OPTION) :] for option in options if option.startswith(COPY_FROM_OPTION)]
        elif instruction.keyword == RUN:
            sources = mount_sources(options)
            for offset, reason in download_faults(instruction.text):
                faults.append((instruction.line_at(offset), reason))
        elif instruction.keyword == ADD:
            resolved = VARIABLE_RE.sub(lambda match: args.get(match[1] or match[2], match[0]), instruction.text)
            if URL_RE.search(resolved):
                faults.append(
                    (
                        instruction.line,
                        f"{ADD} takes a file from a URL, and nothing checks that file. Download it in a {RUN} "
                        f"with a `{CHECKSUM_TOOL} {CHECKSUM_OPTIONS[0]}` line.",
                    )
                )
        for source in sources:
            # A number is the index of a stage of the file.
            reason = None if source.isdigit() else image_fault(source, args, all_stages, approved)
            if reason:
                faults.append((instruction.line, reason))
    return faults


def check(root, dockerfiles, exceptions=EXCEPTIONS):
    """One line `path:line: reason` for each fault of the Dockerfiles that no exception
    excuses, and one line for each exception that excuses no line."""
    approved = load_approved(root)
    used = set()
    faults = []
    for name in dockerfiles:
        text = (root / name).read_text(encoding="utf-8")
        lines = text.splitlines()
        for line, reason in check_file(text, approved):
            excused_by = [e for e in exceptions if e.path == name and e.line_text in lines[line - 1]]
            used.update(excused_by)
            if not excused_by:
                faults.append(f"{name}:{line}: {reason}")
    for exception in exceptions:
        if exception not in used:
            faults.append(
                f"{exception.path}: the exception for a line with `{exception.line_text}` excuses no line of "
                f"this file. Remove it from EXCEPTIONS in scripts/{Path(__file__).name}."
            )
    return faults


def main(argv=None, run=subprocess.run):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)
    dockerfiles = tracked_dockerfiles(args.root, run)
    faults = check(args.root, dockerfiles)
    if faults:
        print("\n".join(faults), file=sys.stderr)
        return 1
    print(f"Dockerfile source check passed: {len(dockerfiles)} Dockerfiles, {len(EXCEPTIONS)} lines with an exception.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

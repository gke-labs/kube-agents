#!/usr/bin/env python3
"""Check that each Dockerfile takes its images and its downloads from a checked source.

The check reads each Dockerfile of the tree that git does not ignore: a file
named `Dockerfile`, `Dockerfile.<name>`, `<name>.Dockerfile` or `Containerfile`
(a `.dockerignore` file is not one). It fails on:

1. a `FROM` whose image is not approved. Approved is: `scratch`, a stage that
   an earlier `FROM ... AS <name>` of the same file defines, or the repository
   and the pin of a `build-time` entry of images.json. `${NAME}` and `$NAME`
   resolve from the `ARG NAME=default` lines above the first `FROM`; a default
   can name an `ARG` above it. A tag variable with no default passes on the
   repository alone when it is the `tagFrom` key of that entry (the build
   gives that tag from the `tagFrom` file);
2. a `COPY --from=<x>` or a `RUN --mount=...,from=<x>` where `<x>` is not a
   stage of the file, not a stage index and not an approved image;
3. an `ADD` with an `http://` or `https://` source and no
   `--checksum=sha256:<digest>` option;
4. a `curl -o <file>` (`--output`) or a `wget -O <file>` (`--output-document`)
   in a `RUN`, when no `sha256sum -c` line after it in the same `RUN` names
   that file. The check option is `--check` or a short option group with `c`.
   Two names agree when their base names are equal.

images.json is the list of approved base images: to approve a new one, add a
`build-time` entry there. EXCEPTIONS holds the lines that the check lets pass,
and NOT_READ holds the Dockerfiles that it does not read, each with its
reason. An exception that excuses no line is a fault. A path of NOT_READ that
is not a Dockerfile of the tree is a fault too.

The limits of the check:

- It reads the text of a Dockerfile only. It does not read a script that a
  Dockerfile copies and runs.
- It does not cover a package install (apt, pip, npm) or a `git clone`.
- It sees a download only in the forms of point 4. It does not see a download
  that goes to a pipe or a redirect, `curl -O`, or `wget` with no `-O`.
- It does not follow an output name that is a positional parameter of the
  shell (`$1`, `${1}`, `$@`, `$*`): it does not see what a shell function
  downloads. An output to `-` or to `/dev/null` is no file.
- It does not test that a failed `sha256sum -c` stops the `RUN` (a `;` with no
  `set -e`, or `|| true`).
- It does not read an `ONBUILD` instruction or a `# syntax=` line. It reads a
  `RUN` in the JSON form as shell text.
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
UTF8_ENCODING = "utf-8"
# The entries of the inventory that are base images of a build.
APPROVED_ORIGIN = "build-time"
# A Dockerfile is a file with this base name, or with this name and a `.<name>` end.
DOCKERFILE_NAME = "Dockerfile"
# A file `<name>.Dockerfile` is a Dockerfile too, and so is a file with the name that podman reads.
DOCKERFILE_SUFFIX = ".Dockerfile"
CONTAINERFILE_NAME = "Containerfile"
# The end of the name of a `.dockerignore` file of a Dockerfile: not a Dockerfile.
IGNORE_FILE_SUFFIX = ".dockerignore"
# The command that lists the files of the tree that git does not ignore: each
# tracked file, and each new file that no ignore rule names, so that a local
# run reads a new Dockerfile before `git add`. scripts/skill_overlay.py lists
# files with the same options. GIT_ROOT_OPTION comes before the root folder.
GIT = "git"
GIT_ROOT_OPTION = "-C"
GIT_LIST_ARGUMENTS = ("ls-files", "-z", "--cached", "--others", "--exclude-standard")
# What ends each name in the output of `git ls-files -z`.
GIT_NAME_END = "\0"
# A Docker Hub repository has these spellings. hack/check-image-inventory.sh
# removes the first two before it compares (its `normalise`); `library/golang`
# is a third spelling of `golang`. The longest prefix is first.
DOCKER_HUB_PREFIXES = ("docker.io/library/", "docker.io/", "library/")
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
# A backslash with the character that it quotes, in a heredoc word with no quotes.
HEREDOC_ESCAPE_RE = re.compile(r"\\(.)")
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
# The option of an `ADD` that makes BuildKit check the file of a URL.
ADD_CHECKSUM_RE = re.compile(r"--checksum=sha256:[0-9a-f]{64}")
# The parts of a shell text: `&&`, `||`, `;`, `|`, a bracket, a backtick, a line
# end, or a word. A quote counts as a space, so a command in `sh -c "..."` is
# read too and a file name has no quotes.
SHELL_TOKEN_RE = re.compile(r"&&|\|\||[;|()`\n]|(?:[^\s'\";|()`&]|&(?!&))+")
STATEMENT_ENDS = ("&&", "||", ";", "\n")
# What ends the arguments of one command in a statement.
COMMAND_ENDS = ("|", "(", ")", "`")
# The short options of each download tool that take an argument (the output
# letter is one of them). A word with one of them before the output letter
# (`-uuser:token`, `-HHost:example.com`) is that option with its argument
# attached, and an `o` in that argument names no file. Each other letter
# before the output letter counts as a flag (`-fsSLo`), also a letter that
# these lists do not name: the check then reads the download.
CURL_ARGUMENT_OPTIONS = "ACDEFHKPQTUXYbcdehmortuwxyz"
WGET_ARGUMENT_OPTIONS = "ABDIOPQRTUXaeilotw"
# For each download tool: the short option that names the output file (alone,
# in a group such as `-fsSLo`, or with the file attached), and the long option.
OUTPUT_OPTIONS = {
    "curl": (re.compile(rf"-[^-{CURL_ARGUMENT_OPTIONS}]*o(?P<file>.*)"), "--output"),
    "wget": (re.compile(rf"-[^-{WGET_ARGUMENT_OPTIONS}]*O(?P<file>.*)"), "--output-document"),
}
# The output names that are no file: the standard output, and the null device
# (`curl -o /dev/null` reads a URL and keeps nothing).
NOT_FILES = ("-", "/dev/null")
# An output name that is a positional parameter of the shell: the name comes
# from the caller of a shell function, and the check does not follow it.
POSITIONAL_PARAMETER_RE = re.compile(r"\$(?:[1-9@*]|\{[1-9@*]\})")
CHECKSUM_TOOL = "sha256sum"
# The check option as the fault text shows it, and each form of it: the long
# option, or a group of short options that holds `c` (`-c`, `-cs`, `-sc`).
CHECKSUM_OPTION = "-c"
CHECKSUM_OPTION_RE = re.compile(r"--check|-(?!-)[a-z]*c[a-z]*")
# The mark of the binary mode before a file name in a checksum line (`<sum> *<file>`).
BINARY_MARK = "*"


class LineException(typing.NamedTuple):
    """One line that the check lets pass."""

    path: str  # the Dockerfile, from the root of the repository
    line_text: str  # a text that the line holds: it finds the line by content, not by number
    reason: str


class NotReadFile(typing.NamedTuple):
    """One Dockerfile that the check does not read."""

    path: str  # the Dockerfile, from the root of the repository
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
        "deploy/docker/Dockerfile",
        "-o /usr/share/keyrings/cloud.google.asc",
        "The apt signing key of the Google Cloud package repository: a key and not a binary. "
        "apt checks the packages against it.",
    ),
)

# The Dockerfiles of the tree that the check does not read: files that this
# repository does not build.
NOT_READ = (
    NotReadFile(
        "third_party/google-skills/gke-app-onboarding/assets/Dockerfile",
        "The upstream copy of a skill asset: a sample for the app of a user. This repository does not edit it.",
    ),
    NotReadFile(
        "agents/platform/skills/gke-app-onboarding/assets/Dockerfile",
        "Generated from the upstream copy and an overlay patch: a sample for the app of a user.",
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
    a list of (pin, `tagFrom` key or None, `buildArg` or "")."""
    approved = {}
    for image in json.loads((root / INVENTORY).read_text(encoding=UTF8_ENCODING))["images"]:
        if image["origin"] != APPROVED_ORIGIN:
            continue
        if "tagFrom" in image:
            key = image["tagFrom"]["key"]
            lines = (root / image["tagFrom"]["file"]).read_text(encoding=UTF8_ENCODING).splitlines()
            pin = next((line.split("=", 1)[1] for line in lines if line.startswith(f"{key}=")), "")
        else:
            key, pin = None, image["tag"]
        approved.setdefault(normalise(image["repository"]), []).append((pin, key, image.get("buildArg", "")))
    return approved


def base_name(name):
    return name.rpartition("/")[2]


def is_dockerfile(name):
    base = base_name(name)
    named = (
        base in (DOCKERFILE_NAME, CONTAINERFILE_NAME)
        or base.startswith(f"{DOCKERFILE_NAME}.")
        or base.endswith(DOCKERFILE_SUFFIX)
    )
    return named and not base.endswith(IGNORE_FILE_SUFFIX)


def list_dockerfiles(root, run=subprocess.run):
    """The Dockerfiles under `root` that git does not ignore, sorted. `run` is the test seam."""
    command = [GIT, GIT_ROOT_OPTION, str(root), *GIT_LIST_ARGUMENTS]
    result = run(command, capture_output=True, text=True, check=True)
    # git names a tracked file that the work tree does not have, and names a file
    # with a merge conflict more than one time.
    names = set(result.stdout.split(GIT_NAME_END))
    return sorted(name for name in names if is_dockerfile(name) and (root / name).is_file())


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
        if not joined.strip():
            # A lone `\` with nothing after it: no instruction.
            continue
        keyword = joined.split(None, 1)[0].upper()
        # `finditer` reads the instruction line only: `joined` gets a new value for each body line.
        for marker in HEREDOC_RE.finditer(joined) if keyword in HEREDOC_KEYWORDS else ():
            # A backslash in a word with no quotes only quotes the next character:
            # `<<\EOF` ends at `EOF`, and `<<\\EOF` ends at `\EOF`.
            open_heredoc = marker["word"] if marker["quote"] else HEREDOC_ESCAPE_RE.sub(r"\1", marker["word"])
            while open_heredoc and index < len(lines):
                line = lines[index]
                index += 1
                if (line.lstrip("\t") if marker["dash"] else line) == open_heredoc:
                    open_heredoc = ""
                else:
                    starts.append((len(joined) + 1, index))
                    joined += "\n" + line
            if open_heredoc:
                # The first heredoc with no end line took the rest of the file: it is the one to name.
                break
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


def resolve(text, args):
    """The text with each `${NAME}` and `$NAME` that `args` holds. Another variable stays as it is."""
    return VARIABLE_RE.sub(lambda match: args.get(match[1] or match[2], match[0]), text)


def image_fault(image, args, stages, approved, require_build_arg=False, source_text=""):
    """Why `image` is not approved, or None when it is: `scratch`, one of `stages`, or the
    repository and the pin of an approved entry. `args` are the ARG defaults that resolve its variables."""
    resolved = resolve(image, args)
    if resolved == SCRATCH or resolved.lower() in stages:
        return None
    repository, pin = split_reference(resolved)
    entries = approved.get(normalise(repository), [])
    raw_repo, raw_pin = split_reference(image)
    for entry_pin, tag_key, build_arg in entries:
        # A tag variable is still in the pin only when no ARG gave it a default.
        if (pin and pin == entry_pin) or (tag_key and pin in (f"${{{tag_key}}}", f"${tag_key}")):
            if require_build_arg and build_arg:
                version_arg = tag_key or (f"{build_arg.removesuffix('_IMAGE')}_VERSION" if build_arg.endswith("_IMAGE") else "")
                pin_ok = (
                    raw_pin in (f"${{{version_arg}}}", f"${version_arg}")
                    if version_arg
                    else bool(VARIABLE_RE.fullmatch(raw_pin))
                )
                go_arg_ok = version_arg != "GOLANG_VERSION" or bool(
                    re.search(r"^ARG GOLANG_VERSION(?:=|$)", source_text, re.MULTILINE)
                )
                if raw_repo not in (f"${{{build_arg}}}", f"${build_arg}") or not pin_ok or not go_arg_ok:
                    want_pin = f"`${{{version_arg}}}`" if version_arg else "an ARG"
                    return (
                        f"the image `{image}` must parameterize repository (`${{{build_arg}}}`) and version ({want_pin}, "
                        "declared on its own `ARG` line for Go builders) so mirrored builds and Go-directive checks reach it."
                    )
            return None
    if not entries:
        return (
            f"the image `{image}` is not approved: the repository `{repository}` is not a `{APPROVED_ORIGIN}` "
            f"entry of {INVENTORY}. To approve a new base image, add a `{APPROVED_ORIGIN}` entry there."
        )
    wanted = " or ".join(f"`{entry_pin}`" for entry_pin, _, _ in entries)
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
    """The files that a `curl` or `wget` call writes through its output option. A name of
    NOT_FILES is no file, and a positional parameter of the shell is not followed."""
    short_option, long_option = OUTPUT_OPTIONS[tool]
    files = []
    for index, argument in enumerate(arguments):
        short = short_option.fullmatch(argument)
        # A quote counts as a space, so `--output-document="/tmp/t"` is two words: the
        # option with nothing after the `=`, and the file as the next word.
        long_file = argument.removeprefix(f"{long_option}=") if argument.startswith(f"{long_option}=") else ""
        if long_file:
            files.append(long_file)
        elif short and short["file"]:
            files.append(short["file"])
        elif short or argument in (long_option, f"{long_option}="):
            files += arguments[index + 1 : index + 2]
    return [name for name in files if name not in NOT_FILES and not POSITIONAL_PARAMETER_RE.fullmatch(name)]


def download_faults(text):
    """(offset, reason) for each `curl` or `wget` call of a `RUN` text that writes a file,
    when no `sha256sum -c` statement after the call names that file."""
    statements = shell_statements(text)
    # (offset, base names of the words of the statement) for each statement with a
    # `sha256sum -c` command. A word can have the mark of the binary mode before the name.
    checksum_lines = [
        (offset, {base_name(other.removeprefix(BINARY_MARK)) for _, other in statement} - {""})
        for statement in statements
        for index, (offset, word) in enumerate(statement)
        if base_name(word) == CHECKSUM_TOOL
        and any(CHECKSUM_OPTION_RE.fullmatch(argument) for argument in command_arguments(statement, index))
    ]
    faults = []
    for statement in statements:
        for index, (offset, word) in enumerate(statement):
            tool = base_name(word)
            if tool not in OUTPUT_OPTIONS:
                continue
            for name in written_files(tool, command_arguments(statement, index)):
                # `/tmp/x.tgz` and `x.tgz` after a `cd /tmp` are one file: the base names decide.
                if not any(start > offset and base_name(name) in names for start, names in checksum_lines):
                    faults.append(
                        (
                            offset,
                            f"`{tool}` writes `{name}`, and no `{CHECKSUM_TOOL} {CHECKSUM_OPTION}` line after it "
                            f"in the same {RUN} names that file. If another check covers that file, add a line "
                            "to EXCEPTIONS in this script with the reason.",
                        )
                    )
    return faults


def check_file(text, approved, require_build_arg=True):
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
                    # As Docker does: a default takes the values of the ARG lines above it, at this line.
                    args[name] = resolve(default.strip(QUOTES), args)
                elif name in global_args:
                    args[name] = global_args[name]
        elif instruction.keyword == FROM:
            image, stage = from_parts(instruction)
            reason = image_fault(
                image, global_args, earlier_stages, approved, require_build_arg=require_build_arg, source_text=text
            )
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
            checked = any(ADD_CHECKSUM_RE.fullmatch(resolve(option, args)) for option in options)
            if URL_RE.search(resolve(instruction.text, args)) and not checked:
                faults.append(
                    (
                        instruction.line,
                        f"{ADD} takes a file from a URL, and nothing checks that file. Give the {ADD} a "
                        f"`--checksum=sha256:<digest>` option, or download the file in a {RUN} with a "
                        f"`{CHECKSUM_TOOL} {CHECKSUM_OPTION}` line.",
                    )
                )
        for source in sources:
            # A number is the index of a stage of the file.
            reason = None if source.isdigit() else image_fault(source, args, all_stages, approved)
            if reason:
                faults.append((instruction.line, reason))
    return faults


def check(root, dockerfiles, exceptions=EXCEPTIONS, not_read=NOT_READ):
    """One line `path:line: reason` for each fault of the Dockerfiles that no exception
    excuses, one line for each exception that excuses no line, and one line for each
    path of `not_read` that is not one of the Dockerfiles."""
    approved = load_approved(root)
    script = f"scripts/{Path(__file__).name}"
    not_read_paths = {entry.path for entry in not_read}
    used = set()
    faults = []
    for name in dockerfiles:
        if name in not_read_paths:
            continue
        text = (root / name).read_text(encoding=UTF8_ENCODING)
        lines = text.splitlines()
        is_literal_from = (
            (name.startswith("agentplugins/") and name.count("/") == 2 and name.endswith(f"/{DOCKERFILE_NAME}"))
            or name.startswith(f"a2a/{DOCKERFILE_NAME}.persona-")
        )
        for line, reason in check_file(text, approved, require_build_arg=not is_literal_from):
            excused_by = [e for e in exceptions if e.path == name and e.line_text in lines[line - 1]]
            used.update(excused_by)
            if not excused_by:
                faults.append(f"{name}:{line}: {reason}")
    for exception in exceptions:
        if exception not in used:
            faults.append(
                f"{exception.path}: the exception for a line with `{exception.line_text}` excuses no line of "
                f"this file. Remove it from EXCEPTIONS in {script}."
            )
    for path in sorted(not_read_paths.difference(dockerfiles)):
        faults.append(
            f"{path}: NOT_READ names this file, and it is not a Dockerfile of the tree. Remove it from "
            f"NOT_READ in {script}."
        )
    return faults


def main(argv=None, run=subprocess.run):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args(argv)
    dockerfiles = list_dockerfiles(args.root, run)
    faults = check(args.root, dockerfiles)
    if faults:
        print("\n".join(faults), file=sys.stderr)
        return 1
    print(
        f"Dockerfile source check passed: {len(dockerfiles)} Dockerfiles, {len(NOT_READ)} not read, "
        f"{len(EXCEPTIONS)} lines with an exception."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

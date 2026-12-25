"""`check_literal_from` in hack/check-image-inventory.sh fails when an agent
plugin Dockerfile's literal `FROM` pin and the inventory's entry move apart,
and fails closed on a Dockerfile that is anything other than comment lines,
blank lines, `FROM <ref>`, the upgrade line the script declares as
DEBIAN_UPGRADE_RUN, and `COPY <src> /`. The FROM and the COPY are the lines
both plugin builders (`docker build` and the crane reader in
agentplugins/lib/plugin_image.sh) read alike; the RUN is the one command a
docker build runs, which takes Debian's security updates and which the crane
reader cannot run. The fence carries no grammar; it compares the stripped body
to those three lines.

The plugin images pin `debian:trixie-slim` by digest in a literal FROM rather than an
ARG pair, so `check_base_image` never reaches them. CI only ever runs the script
on a tree where this check passes, so its fail paths would otherwise execute
nowhere. The function is lifted from the script's own text and run under bash
against a synthetic Dockerfile, as
tests/test_check_image_inventory_go_directive.py does for the Go directive.
"""

import pathlib
import subprocess
import sys
import tempfile
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _lift_shell import lift_constant, lift_function  # noqa: E402

_REPO_ROOT = _HERE.parent
_SCRIPT = _REPO_ROOT / "hack" / "check-image-inventory.sh"

# Lifted by name: a rename fails here loudly instead of silently shrinking
# what is tested. repo_of and pin_of read images.json through jq and are
# stubbed below instead, as test_check_image_inventory_operator_pins.py does:
# jq is not on the Python test runner's PATH.
_LIFTED_FUNCTIONS = ("fail", "normalise", "check_literal_from")

# The call sites, asserted present because the lift below supplies its own;
# the third argument is the COPY source each plugin Dockerfile names.
_CALL_SITES = (
    "check_literal_from debian agentplugins/pubsub-platform/Dockerfile files/platforms/pubsub/",
    "check_literal_from debian agentplugins/gke-stockout-investigator/Dockerfile files/",
    # A persona image: the persona directory is the context, the payload /files/.
    "check_literal_from debian a2a/Dockerfile.persona-cluster . /files/",
    "check_literal_from debian a2a/Dockerfile.persona-tse . /files/",
    "check_literal_from debian a2a/Dockerfile.persona-fleet-audit . /files/",
    "check_literal_from debian a2a/Dockerfile.persona-fleet-audit-project . /files/",
    "check_literal_from debian a2a/Dockerfile.persona-helpers . /files/",
    "check_literal_from debian a2a/Dockerfile.persona-helpers-cluster . /files/",
    "check_literal_from debian a2a/Dockerfile.persona-project-planner . /files/",
    "check_literal_from debian a2a/Dockerfile.persona-triage . /files/",
)

# The sweep after the call sites: a plugin Dockerfile the fence never saw is
# a failure, so a third plugin copied from the pair cannot drift unnoticed.
# Its invocation is asserted as a whole line, because the bare name also
# occurs in the function's definition and in a comment.
_SWEEP = "check_plugin_dockerfiles_are_fenced"
_SWEEP_INVOCATION = f"\n{_SWEEP}\n"
_PLUGIN_DIR_DECLARATION = "readonly PLUGIN_DIR=agentplugins"
_UNFENCED = "has no check_literal_from call"

_NAME = "debian"
_REPOSITORY = "docker.io/library/debian"
_PIN = "trixie-slim@sha256:" + "a" * 64
_OTHER_PIN = "trixie-slim@sha256:" + "b" * 64
_SRC = "files/"
_SHAPE = "must be exactly three lines"
# The upgrade line, declared once in the script and read from there: the bash
# under test gets the declaration itself, and the Dockerfiles planted here
# carry its value.
_RUN_CONSTANT = "DEBIAN_UPGRADE_RUN"
_RUN_DECLARATION = lift_constant(_RUN_CONSTANT, _SCRIPT.read_text(), _SCRIPT)
_RUN = _RUN_DECLARATION.strip().removeprefix(f"readonly {_RUN_CONSTANT}='").removesuffix("'")
# What the line has to do, each as a command of the line: the test that reads
# the declaration looks for these, so a declaration emptied of one fails here
# and not only in a scan of a published image.
_RUN_COMMANDS = (
    "apt-get update -o APT::Update::Error-Mode=any",
    "apt-get upgrade -y --no-install-recommends",
    'held="$(apt-mark showhold)"',
    'if [ -n "${held}" ]; then echo "held packages block the upgrade: ${held}" >&2; exit 1; fi',
    'simulated="$(apt-get -s dist-upgrade)"',
    'if printf "%s\\n" "${simulated}" | grep "^Inst" >&2; then echo "the upgrade kept a package back" >&2; exit 1; fi',
    "rm -rf /var/lib/apt/lists/*",
)
# Where the four commands of the two guards sit in _RUN_COMMANDS.
_GUARDS = slice(2, 6)
# The forms the line had, which fail open: a plain `apt-get update` exits 0
# when it fetched no index, and a pipeline or a bare `test -z "$(...)"` under
# `sh -c` takes grep's or test's status and drops apt's.
_FAIL_OPEN_FORMS = (
    "apt-get update &&",
    "apt-get -s dist-upgrade |",
    'test -z "$(apt-mark showhold)"',
)
_COMMAND_SEPARATOR = " && "
_RUN_KEYWORD = "RUN "
# How a Dockerfile usually breaks a long RUN, which the fence refuses here.
_CONTINUATION = " \\\n    && "
# The Dockerfiles the fence holds, read from the tree with the script's own two
# globs (check_plugin_dockerfiles_are_fenced), so a new one is covered here
# without an edit. A persona Dockerfile's .dockerignore matches its glob too.
_DOCKERIGNORE_SUFFIX = ".dockerignore"
_SHIPPED_DOCKERFILES = tuple(
    sorted(
        path.relative_to(_REPO_ROOT).as_posix()
        for pattern in ("agentplugins/*/Dockerfile", "a2a/Dockerfile.persona-*")
        for path in _REPO_ROOT.glob(pattern)
        if path.suffix != _DOCKERIGNORE_SUFFIX
    )
)
# The Dockerfile a failure points to for the upgrade line, declared in the
# script and lifted with the function that reads it.
_EXAMPLE_CONSTANT = "UPGRADE_RUN_EXAMPLE"
_EXAMPLE_DECLARATION = lift_constant(_EXAMPLE_CONSTANT, _SCRIPT.read_text(), _SCRIPT)
_MISSING_RUN = "the upgrade RUN is missing: copy the RUN line from a2a/Dockerfile.persona-cluster"


def _run_check(dockerfile: str, pin: str = _PIN, src: str = _SRC, dest: str = "") -> subprocess.CompletedProcess:
    text = _SCRIPT.read_text()
    functions = "".join(lift_function(name, text, _SCRIPT) for name in _LIFTED_FUNCTIONS)
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "Dockerfile").write_text(dockerfile, encoding="utf-8")
        script = (
            "set -u\nstatus=0\nINVENTORY=images.json\n" + _RUN_DECLARATION + _EXAMPLE_DECLARATION +
            f'repo_of() {{ echo "{_REPOSITORY}"; }}\n'
            f'pin_of() {{ echo "{pin}"; }}\n'
            + functions
            + f"check_literal_from {_NAME} Dockerfile {src} {dest}\nexit $status\n"
        )
        return subprocess.run(
            ["bash", "-c", script], cwd=root, capture_output=True, text=True, check=False
        )


def _run_persona_sweep(fenced: bool) -> subprocess.CompletedProcess:
    """Plant a2a/Dockerfile.persona-x in the shape, fence it or not, then sweep."""
    text = _SCRIPT.read_text()
    functions = "".join(lift_function(name, text, _SCRIPT) for name in _LIFTED_FUNCTIONS + (_SWEEP,))
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "a2a").mkdir()
        (root / "a2a" / "Dockerfile.persona-x").write_text(f"FROM debian:{_PIN}\n{_RUN}\nCOPY . /files/\n", encoding="utf-8")
        call = f"check_literal_from {_NAME} a2a/Dockerfile.persona-x . /files/\n" if fenced else ""
        script = (
            f"set -u\nstatus=0\nINVENTORY=images.json\n{_PLUGIN_DIR_DECLARATION}\n{_RUN_DECLARATION}{_EXAMPLE_DECLARATION}"
            f'repo_of() {{ echo "{_REPOSITORY}"; }}\n'
            f'pin_of() {{ echo "{_PIN}"; }}\n'
            + functions
            + call
            + f"{_SWEEP}\nexit $status\n"
        )
        return subprocess.run(
            ["bash", "-c", script], cwd=root, capture_output=True, text=True, check=False
        )


def _run_sweep(present: tuple, fenced: tuple, body: str = None) -> subprocess.CompletedProcess:
    """Plant `body` (default: the shape, pinned as the inventory) as the Dockerfile
    of every plugin in `present`, fence those in `fenced`, then sweep."""
    if body is None:
        body = f"FROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n"
    text = _SCRIPT.read_text()
    functions = "".join(lift_function(name, text, _SCRIPT) for name in _LIFTED_FUNCTIONS + (_SWEEP,))
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        for plugin in present:
            plugin_dir = root / "agentplugins" / plugin
            plugin_dir.mkdir(parents=True)
            (plugin_dir / "Dockerfile").write_text(body, encoding="utf-8")
        calls = "".join(f"check_literal_from {_NAME} agentplugins/{plugin}/Dockerfile {_SRC}\n" for plugin in fenced)
        script = (
            f"set -u\nstatus=0\nINVENTORY=images.json\n{_PLUGIN_DIR_DECLARATION}\n{_RUN_DECLARATION}{_EXAMPLE_DECLARATION}"
            f'repo_of() {{ echo "{_REPOSITORY}"; }}\n'
            f'pin_of() {{ echo "{_PIN}"; }}\n'
            + functions
            + calls
            + f"{_SWEEP}\nexit $status\n"
        )
        return subprocess.run(
            ["bash", "-c", script], cwd=root, capture_output=True, text=True, check=False
        )


class CheckLiteralFromTest(unittest.TestCase):
    def test_the_one_shape_passes(self):
        # The three instruction lines, with comment and blank lines of any
        # content around them: a commented-out `docker build \` block, an em
        # dash, a `# word=` note below the FROM, which is a comment to Docker
        # and to the fence alike.
        for text in (
            f"FROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM {_REPOSITORY}:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"# docker build --platform linux/amd64 \\\n#   -t plugin .\n\nFROM debian:{_PIN}\n\n  # Pinned by digest \u2014 see images.json \u2026\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN}\n# platform=linux/amd64 is the only one the operator schedules\n{_RUN}\nCOPY {_SRC} /\n",
        ):
            with self.subTest(text=text):
                result = _run_check(text)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_drifted_digest_fails_naming_the_dockerfile(self):
        result = _run_check(f"FROM debian:{_OTHER_PIN}\n{_RUN}\nCOPY {_SRC} /\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Dockerfile: FROM pins", result.stderr)
        self.assertIn(_PIN, result.stderr)

    def test_drifted_inventory_fails(self):
        result = _run_check(f"FROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n", pin=_OTHER_PIN)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(_OTHER_PIN, result.stderr)

    def test_anything_else_fails_closed_with_the_shape(self):
        # Every form the two builders would read differently, and every form
        # that is merely not the shape: refused with the expected lines and
        # the body found, never reported as a pin in step or as drift.
        cases = (
            f"from debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"From debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"  FROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM  debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM\tdebian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN} AS base\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN}\tAS base\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN}\x0bAS base\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM --platform=linux/amd64 debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM --platform=linux/arm64 debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN}\r\n{_RUN}\nCOPY {_SRC} /\r\n",
            f"\ufeffFROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN}\n FROM debian:{_OTHER_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN} \\\n    AS base\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN} AS base\nRUN echo \\\\\nFROM debian:{_OTHER_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM golang:1.27-alpine AS build\nFROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN}\nRUN rm -rf /bin\n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN}\n{_RUN}\nCOPY <<EOF /x\nFROM debian:{_OTHER_PIN}\nEOF\n",
            f"FROM debian:{_PIN}\n{_RUN}\nCOPY <<EOF /\n",
            f"FROM debian:{_PIN}\n{_RUN}\nCOPY --from=alpine:latest /bin/busybox /bin/busybox\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN}\n{_RUN}\ncopy --chown=1000:1000 {_SRC} /\n",
            f"FROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /opt/plugin\n",
            f"FROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /filesystem\n",
            f"FROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /files/\n",
            f"FROM debian:{_PIN}\n{_RUN}\nCOPY other/ /\n",
            f"FROM debian:{_PIN}\n",
            f"FROM \n{_RUN}\nCOPY {_SRC} /\n",
            f"FROM docker.io/library/\n{_RUN}\nCOPY {_SRC} /\n",
            f"COPY {_SRC} /\n",
            "",
        )
        for text in cases:
            with self.subTest(text=text):
                result = _run_check(text)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(_SHAPE, result.stderr)
                self.assertNotIn("FROM pins", result.stderr)

    def test_a_missing_altered_or_moved_upgrade_fails_closed_with_the_shape(self):
        # The upgrade is the one RUN the shape has: without it the image keeps
        # the pinned base's packages, and any other command there would pass
        # as it. Each case is the shape with one change to that line.
        guards_dropped = _RUN_KEYWORD + _COMMAND_SEPARATOR.join(
            _RUN_COMMANDS[: _GUARDS.start] + _RUN_COMMANDS[_GUARDS.stop :]
        )
        continued = _RUN.replace(_COMMAND_SEPARATOR, _CONTINUATION)
        cases = {
            "missing": f"FROM debian:{_PIN}\nCOPY {_SRC} /\n",
            "after the COPY": f"FROM debian:{_PIN}\nCOPY {_SRC} /\n{_RUN}\n",
            "before the FROM": f"{_RUN}\nFROM debian:{_PIN}\nCOPY {_SRC} /\n",
            "twice": f"FROM debian:{_PIN}\n{_RUN}\n{_RUN}\nCOPY {_SRC} /\n",
            "both guards dropped": f"FROM debian:{_PIN}\n{guards_dropped}\nCOPY {_SRC} /\n",
            "no upgrade": f"FROM debian:{_PIN}\n{_RUN.replace('apt-get upgrade', 'apt-get install')}\nCOPY {_SRC} /\n",
            "a command added": f"FROM debian:{_PIN}\n{_RUN} && rm -rf /bin\nCOPY {_SRC} /\n",
            "a trailing blank": f"FROM debian:{_PIN}\n{_RUN} \nCOPY {_SRC} /\n",
            "indented": f"FROM debian:{_PIN}\n  {_RUN}\nCOPY {_SRC} /\n",
            "lowercase keyword": f"FROM debian:{_PIN}\nrun{_RUN[3:]}\nCOPY {_SRC} /\n",
            "a flag": f"FROM debian:{_PIN}\nRUN --network=none{_RUN[3:]}\nCOPY {_SRC} /\n",
            "continued over lines": f"FROM debian:{_PIN}\n{continued}\nCOPY {_SRC} /\n",
            "commented out": f"FROM debian:{_PIN}\n# {_RUN}\nCOPY {_SRC} /\n",
        }
        for command in _RUN_COMMANDS:
            kept = [c for c in _RUN_COMMANDS if c != command]
            cases[f"without `{command}`"] = (
                f"FROM debian:{_PIN}\n{_RUN_KEYWORD}{_COMMAND_SEPARATOR.join(kept)}\nCOPY {_SRC} /\n"
            )
        for name, text in cases.items():
            with self.subTest(case=name):
                self.assertNotEqual(text, f"FROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n")
                result = _run_check(text)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(_SHAPE, result.stderr)
                self.assertNotIn("FROM pins", result.stderr)

    def test_the_declared_upgrade_line_is_the_commands_it_has_to_run(self):
        # The fence compares to the declaration, so the declaration is what
        # decides the image: it is these commands, in order, and no more.
        self.assertEqual(_RUN, _RUN_KEYWORD + _COMMAND_SEPARATOR.join(_RUN_COMMANDS))
        # Each takes its own status into the `&&` chain: none of the forms
        # that let a failed fetch, hold list or simulation pass is in it.
        for form in _FAIL_OPEN_FORMS:
            self.assertNotIn(form, _RUN)
        # And the reader above is not vacuous: a declaration without a guard
        # is a different line.
        for command in _RUN_COMMANDS:
            kept = [c for c in _RUN_COMMANDS if c != command]
            self.assertNotEqual(_RUN, _RUN_KEYWORD + _COMMAND_SEPARATOR.join(kept))

    def test_an_instruction_after_the_copy_fails_closed_with_the_shape(self):
        # The three lines, right and in order, and then a fourth: the count is
        # what refuses it, since the first three are all the fence reads.
        for fourth in ("RUN rm -rf /bin", "USER 0", f"COPY {_SRC} /opt/", "ENTRYPOINT [\"/bin/sh\"]"):
            with self.subTest(fourth=fourth):
                result = _run_check(f"FROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n{fourth}\n")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(_SHAPE, result.stderr)
                self.assertNotIn(_MISSING_RUN, result.stderr)

    def test_the_old_two_line_shape_is_told_to_copy_the_upgrade_line(self):
        # A Dockerfile copied from before the upgrade, or written from memory:
        # the FROM and the COPY, right, and nothing between them.
        result = _run_check(f"FROM debian:{_PIN}\nCOPY {_SRC} /\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(_MISSING_RUN, result.stderr)
        self.assertIn(_SHAPE, result.stderr)
        # Not for a body that is wrong some other way: there the lines found
        # are the message.
        for text in (
            f"FROM debian:{_PIN}\nCOPY other/ /\n",
            f"FROM debian:{_PIN}\nRUN apt-get upgrade -y\nCOPY {_SRC} /\n",
            f"FROM debian:{_PIN}\n",
        ):
            with self.subTest(text=text):
                result = _run_check(text)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(_MISSING_RUN, result.stderr)

    def test_every_dockerfile_in_the_tree_has_a_call_site(self):
        # _CALL_SITES is a list kept by hand, and the tree is not: a new
        # persona or plugin Dockerfile fails here until both name it.
        self.assertTrue(_SHIPPED_DOCKERFILES, "the globs matched no Dockerfile")
        text = _SCRIPT.read_text()
        for path in _SHIPPED_DOCKERFILES:
            with self.subTest(dockerfile=path):
                call = f"check_literal_from {_NAME} {path} "
                self.assertIn(
                    f"\n{call}",
                    text,
                    f"add a `{call}<COPY source> [<COPY destination>]` line to hack/check-image-inventory.sh",
                )
                self.assertEqual(
                    sum(site.startswith(call) for site in _CALL_SITES),
                    1,
                    f"add that line to _CALL_SITES in {pathlib.Path(__file__).name}",
                )
        self.assertEqual(len(_CALL_SITES), len(_SHIPPED_DOCKERFILES), "_CALL_SITES names a Dockerfile the tree does not hold")

    def test_every_shipped_dockerfile_holds_the_upgrade_before_its_copy(self):
        for path in _SHIPPED_DOCKERFILES:
            with self.subTest(dockerfile=path):
                lines = [
                    line
                    for line in (_REPO_ROOT / path).read_text().splitlines()
                    if line.strip() and not line.lstrip().startswith("#")
                ]
                self.assertEqual(len(lines), 3, lines)
                self.assertTrue(lines[0].startswith("FROM "), lines[0])
                self.assertEqual(lines[1], _RUN)
                self.assertTrue(lines[2].startswith("COPY "), lines[2])

    def test_invisible_bytes_are_shown_in_the_failure_unfolded(self):
        result = _run_check(f"FROM\tdebian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\r\n")
        self.assertIn(f"FROM^Idebian:{_PIN}$", result.stderr)
        self.assertIn("COPY files/ /^M$", result.stderr)

    def test_equals_in_the_leading_comments_fails_closed(self):
        # `# syntax=` names a frontend image BuildKit pulls and runs, unpinned,
        # and BuildKit reads the blanks around the key wider than any class
        # worth transcribing (a form feed or a mid-line CR counts), so the
        # fence refuses any `=` in the leading run of comments by name, before
        # comments are dropped. That run is wider than Docker's directive
        # window on purpose (a directive behind a shebang line is live), so a
        # comment with `=` above a plain comment is refused too, and belongs
        # below the FROM, where test_the_one_shape_passes accepts it.
        for text, line in (
            (f"# syntax=docker/dockerfile:1\nFROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n", "# syntax=docker/dockerfile:1"),
            (f"#\x0csyntax=docker/dockerfile:1\nFROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n", "#^Lsyntax=docker/dockerfile:1"),
            (f"#\rsyntax=docker/dockerfile:1\nFROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n", "#^Msyntax=docker/dockerfile:1"),
            (f"#!/usr/bin/env -S docker build -f\n# syntax=docker/dockerfile:1\nFROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n", "# syntax=docker/dockerfile:1"),
            (f"# a note first\n#escape=`\nFROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n", "#escape=`"),
            (f"# digest=0123abcd is what the tag resolved to\nFROM debian:{_PIN}\n{_RUN}\nCOPY {_SRC} /\n", "# digest=0123abcd is what the tag resolved to"),
        ):
            with self.subTest(text=text):
                result = _run_check(text)
                self.assertNotEqual(result.returncode, 0)
                # The offending line is rendered through cat -vt, so a CR or
                # FF in it shows as ^M or ^L instead of moving the cursor.
                self.assertIn(f"line '{line}' holds '=' in the leading run of comments", result.stderr)
                self.assertNotIn("FROM pins", result.stderr)

    def test_script_calls_the_check_for_plugin_dockerfiles(self):
        text = _SCRIPT.read_text()
        for call in _CALL_SITES:
            self.assertIn(call, text)
        self.assertIn(_PLUGIN_DIR_DECLARATION, text)
        self.assertIn(_SWEEP_INVOCATION, text)

    def test_a_plugin_dockerfile_without_a_fence_call_fails_naming_it(self):
        result = _run_sweep(present=("alpha", "beta"), fenced=("alpha",))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"agentplugins/beta/Dockerfile {_UNFENCED}", result.stderr)
        self.assertNotIn("agentplugins/alpha/Dockerfile", result.stderr)

    def test_every_plugin_dockerfile_fenced_passes(self):
        result = _run_sweep(present=("alpha", "beta"), fenced=("alpha", "beta"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_a_fenced_dockerfile_that_fails_the_fence_counts_as_fenced(self):
        # The fence records the file before it judges it, so a file it refuses
        # is reported once, as drift or as the shape, and not a second time as
        # unfenced. Both exits are covered: drift is the function's last
        # statement, the shape fault returns early.
        for body, reported in (
            (f"FROM debian:{_OTHER_PIN}\n{_RUN}\nCOPY {_SRC} /\n", "FROM pins"),
            (f"FROM debian:{_PIN}\nRUN rm -rf /bin\n{_RUN}\nCOPY {_SRC} /\n", _SHAPE),
        ):
            with self.subTest(body=body):
                result = _run_sweep(present=("alpha",), fenced=("alpha",), body=body)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reported, result.stderr)
                self.assertNotIn(_UNFENCED, result.stderr)


    def test_a_persona_dockerfile_takes_its_copy_destination(self):
        # A persona image copies its context to /files/, where profilepod
        # mounts it; the call names that destination, and the plugin shape's
        # `/` is refused for it, as is a persona shape under a plugin call.
        persona = f"FROM debian:{_PIN}\n{_RUN}\nCOPY . /files/\n"
        result = _run_check(persona, src=".", dest="/files/")
        self.assertEqual(result.returncode, 0, result.stderr)
        for body, dest in (
            (f"FROM debian:{_PIN}\n{_RUN}\nCOPY . /\n", "/files/"),
            (persona, ""),
        ):
            with self.subTest(body=body, dest=dest):
                result = _run_check(body, src=".", dest=dest)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(_SHAPE, result.stderr)

    def test_an_unfenced_persona_dockerfile_fails_naming_it(self):
        result = _run_persona_sweep(fenced=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"a2a/Dockerfile.persona-x {_UNFENCED}", result.stderr)
        self.assertEqual(_run_persona_sweep(fenced=True).returncode, 0)


if __name__ == "__main__":
    unittest.main()

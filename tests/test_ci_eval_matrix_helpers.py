"""Two helpers of hack/ci-eval-pr.sh answer without starting a program.

entry_case_name gives a matrix entry's case name and list_has_line looks a
line up in a roster. Three loops that read the eval matrix call them where
each ran `basename "$(dirname ...)"` or a `grep -qxF` once for each entry it
read. These tests hold each helper to the program it stands in for, hold
that the usual input starts none, and hold the four call sites in those
three loops.
"""

import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from _lift_shell import lift_function  # noqa: E402

_CI_EVAL = pathlib.Path(__file__).resolve().parents[1] / "hack" / "ci-eval-pr.sh"
_SHELL_TIMEOUT_SECONDS = 60

# The shape check_case_entries accepts, then other shapes (the programs' own).
_ENTRIES = [
    "./tasks/a-case/task.yaml", "./tasks/a.b_c-d/task.yaml", "./tasks/nested/a-case/task.yaml",
    "./tasks/a-case//task.yaml", "./tasks/a-case///task.yaml", "./tasks//task.yaml", "./tasks/./task.yaml",
    "./tasks/a case/task.yaml", "./tasks/*/task.yaml", "./tasks/[ab]/task.yaml", "./tasks/task.yaml/task.yaml",
    "./tasks/a-case\n/task.yaml", "./tasks/a\ncase/task.yaml",
    "tasks/a-case/task.yaml", "/tasks/a-case/task.yaml", "./tasks/a-case/task.yaml/", "./tasks/a-case/other.yaml",
    "task.yaml", "/",
]
# (list, line): whole-line and fixed-string, as `grep -qxF` matches.
_LOOKUPS = [
    ("", ""), ("", "a"), ("a", ""), ("a", "a"), ("a", "b"), ("a\nb", "b"), ("a\nb", "ab"), ("ab", "a"),
    ("a\nb\n", ""), ("a\n\nb", ""), ("a b", "a"), (" a", "a"), ("a\r\nb", "a"), ("*", "a"), ("a", "*"),
    ("*", "*"), ("abc", "a.c"), ("[a]", "a"), ("-n", "-n"), ("a\nb", "a\nb"), ("a\nb", "b\nq"), ("a\nb", "q\nr"),
    ("./tasks/a/task.yaml\n./tasks/b/task.yaml", "./tasks/b/task.yaml"),
    ("./tasks/a/task.yaml\n./tasks/b/task.yaml", "tasks/b/task.yaml"),
]
# Two lines an entry, each one %q word: the helper's answer, then the programs'.
_NAME_LOOP = """
for entry in "$@"; do
  entry_case_name "${entry}"
  printf '%q\\n%q\\n' "${ENTRY_CASE_NAME}" "$(basename "$(dirname "${entry}")")"
done
"""
_LOOKUP_LOOP = """
while [ "$#" -gt 0 ]; do
  if list_has_line "$1" "$2"; then echo yes; else echo no; fi
  if grep -qxF -- "$2" <<< "$1"; then echo yes; else echo no; fi
  shift 2
done
"""
_PRINT_NAME = 'entry_case_name "$1"; echo "${ENTRY_CASE_NAME}"'
_PRINT_LISTED = 'list_has_line "$1" "$2" && echo listed'


class MatrixHelpersTest(unittest.TestCase):
    def run_helper(self, function, body, args, recorded=()):
        """Run `body` under the lifted function; return the result and which
        of the `recorded` programs it started (each still runs for real)."""
        calls = None
        env = None
        if recorded:
            path = pathlib.Path(tempfile.mkdtemp())
            self.addCleanup(shutil.rmtree, path)
            calls = path / "calls"
            for name in recorded:
                (path / name).write_text(f'#!/bin/sh\necho {name} >> "{calls}"\nexec "{shutil.which(name)}" "$@"\n')
                (path / name).chmod(0o755)
            env = {"PATH": str(path)}
        script = lift_function(function, _CI_EVAL.read_text(), _CI_EVAL) + "set -euo pipefail\n" + body
        result = subprocess.run([shutil.which("bash"), "-c", script, "bash", *args], capture_output=True, text=True,
                                timeout=_SHELL_TIMEOUT_SECONDS, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout, sorted(calls.read_text().split()) if calls and calls.exists() else []

    def assert_pairs_agree(self, stdout, inputs):
        lines = stdout.splitlines()
        self.assertEqual(len(lines), 2 * len(inputs), stdout)
        for index, value in enumerate(inputs):
            with self.subTest(input=value):
                self.assertEqual(lines[2 * index], lines[2 * index + 1])
        return lines

    def test_the_name_is_what_basename_of_dirname_gives(self):
        stdout, _ = self.run_helper("entry_case_name", _NAME_LOOP, _ENTRIES)
        self.assertEqual(self.assert_pairs_agree(stdout, _ENTRIES)[0], "a-case")

    def test_a_matrix_entry_starts_no_program_and_a_doubled_slash_goes_to_them(self):
        # The expansion comes out empty at a doubled slash, and an empty name
        # would match an empty roster in the part step.
        programs = ("basename", "dirname")
        for entry, started in (("./tasks/a-case/task.yaml", []), ("./tasks/a-case//task.yaml", list(programs))):
            with self.subTest(entry=entry):
                self.assertEqual(self.run_helper("entry_case_name", _PRINT_NAME, [entry], programs), ("a-case\n", started))

    def test_a_line_is_listed_when_grep_says_so(self):
        stdout, _ = self.run_helper("list_has_line", _LOOKUP_LOOP, [part for pair in _LOOKUPS for part in pair])
        self.assertEqual(set(self.assert_pairs_agree(stdout, _LOOKUPS)), {"yes", "no"})

    def test_a_one_line_lookup_starts_no_program_and_a_two_line_one_goes_to_grep(self):
        for line, started in (("b", []), ("q\nb", ["grep"])):
            with self.subTest(line=line):
                self.assertEqual(self.run_helper("list_has_line", _PRINT_LISTED, ["a\nb\nc", line], ("grep",)), ("listed\n", started))

    def test_the_three_loops_call_the_helpers(self):
        # The helpers and the programs agree, so the tests above still pass
        # when a call site goes back to its program. This one reads each
        # loop's code lines (no comment lines, no indentation) for the four
        # calls and for the names of the programs they stand in for. It does
        # not see another program put in a loop. The part step keeps its own
        # grep lookups, so only the name is held there.
        text = _CI_EVAL.read_text()
        duplicates = text.index('for ENTRY in "${NIGHTLY_TASKS[@]}"; do\n')
        name_call = 'entry_case_name "${ENTRY}"\nNAME="${ENTRY_CASE_NAME}"\n'
        loops = {
            "the nightly tier's duplicate check": (text[duplicates:text.index("\ndone\n", duplicates)],
                                                   'if list_has_line "${PRESUBMIT_ENTRIES}" "${ENTRY}"; then\n',
                                                   ("grep", "basename", "dirname")),
            "the inject lane's exclusions": (text[text.index("INJECT_LANE_KEPT=()"):text.index("TASKS=(${INJECT_LANE_KEPT[@]+")],
                                             name_call + 'if list_has_line "${INJECT_LANE_EXCLUDED}" "${NAME}"; then\n',
                                             ("grep", "basename", "dirname")),
            "the nightly part": (text[text.index("NIGHTLY_PART_KEPT=()"):text.index("TASKS=(${NIGHTLY_PART_KEPT[@]+")],
                                 name_call, ("basename", "dirname")),
        }
        for name, (loop, calls, programs) in loops.items():
            code = "".join(line.strip() + "\n" for line in loop.split("\n") if not line.lstrip().startswith("#"))
            with self.subTest(loop=name):
                self.assertIn(calls, code)
                for program in programs:
                    self.assertNotIn(program, code)


if __name__ == "__main__":
    unittest.main()

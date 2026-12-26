"""A failing file in the `make test-python` sweep still fails the build.

The sweep runs PYTHON_TEST_FILES concurrently, so a file's verdict can no
longer be a shell variable -- a subprocess cannot assign one the parent will
see. It travels through a per-file file in a temp directory instead, and that
is a channel with ways to go quiet: a write that fails, a name that collides,
a parent loop that reads the wrong path. Every one of them looks the same from
outside -- `make test-python` exits 0 with a red file in the run -- which is
the failure this repository's suite most needs not to have.

Nothing else covers it. `scripts/test_test_discovery.py` checks which
directories the sweep *reaches*; this checks what its verdict does to the exit
status. Both job counts run, because serial and concurrent are separate paths
through the same macro and only the concurrent one is new.

Most of this drives `sweep_python_test_files` directly through a wrapper
makefile rather than through `make test-python`, which is worth the indirection
purely for time: the target's missing-import preflight imports every third-party
package in `PYTHON_TEST_IMPORTS` (in a single Python process), and paying that
on every case adds needless overhead. One case does go through the real target, since
what the macro leaves in `$failed` matters only if the caller turns it into a
non-zero exit.

RunOrderTest at the end is about a different property of the same macro: the
order it hands files to the workers. The long files go first, by the seconds
recorded in scripts/python_test_durations.tsv, and the cases there hold the
feed to a permutation of PYTHON_TEST_FILES. scripts/test_python_test_shards.py
holds the script that reads the durations; these cases hold what make does
with it.
"""

import contextlib
import os
import pathlib
import posixpath
import re
import subprocess
import sys
import tempfile
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _run_make import run_make  # noqa: E402
from testing import no_live_gcloud  # noqa: E402

REPO_ROOT = _HERE.parent

#: A file in a directory that does not exist, so the worker's regular-file
#: check fails before the per-file command runs at all. Cheaper than a file
#: holding a deliberately failing test, and it exercises the same path out of
#: the worker.
MISSING_FILE = "nosuchdir/test_missing.py"
#: A name nothing writes under the fixture directory: a path whose directory
#: exists and whose file does not, which is the shape the `cd` would not catch.
ABSENT_FILE = "test_absent.py"
#: The old way to narrow a run, which the per-file sweep must refuse rather
#: than accept and ignore.
DIRS_OVERRIDE = "PYTHON_TEST_DIRS=tests/"
#: The refusal's own example of narrowing a run, as make prints it: the
#: variable and a double-quoted shell expression.
EXAMPLE_PATTERN = re.compile(r'PYTHON_TEST_FILES="[^"]*"')
#: Where the example's glob looks, and two files for it to match. The shape
#: that broke needs the glob to expand to more than one path to show itself.
EXAMPLE_DIR = "tests"
EXAMPLE_FILES = ("test_a.py", "test_b.py")
#: Three dummy paths for malformed-shard tests: at least as many files as the
#: largest shard denominator (`3`) in those cases so `"0/3"` cannot be masked
#: by an empty trailing shard.
MALFORMED_SHARD_FILES = "test_a.py test_b.py test_c.py"
#: Expands a shell assignment and prints the value it assigned.
EXPAND_ASSIGNMENT = 'eval "$1" && printf %s "$PYTHON_TEST_FILES"'
#: The two fixture files `fixture_files` writes: one test that passes and one
#: that fails, side by side in one directory, so a case can show that the
#: failing one does not take its sibling down with it.
GREEN_FILE = "test_green.py"
RED_FILE = "test_red.py"
GREEN_SOURCE = """\
import unittest


class GreenTest(unittest.TestCase):
    def test_passes(self):
        pass
"""
RED_SOURCE = """\
import unittest


class RedTest(unittest.TestCase):
    def test_fails(self):
        self.fail("planted")
"""
#: Emptying it skips the target's missing-import preflight, which runs a
#: Python process to import every listed package -- pure cost here.
NO_PREFLIGHT = "PYTHON_TEST_IMPORTS="
#: A tiny non-omitted module and test for CoverageStrictTest, so `coverage xml`
#: and `coverage report` walk a one-file COVERAGE_ROOT instead of the whole
#: repository.
COVERAGE_SUBJECT_FILE = "subject.py"
COVERAGE_SUBJECT_SOURCE = "VALUE = 1\n"
COVERAGE_COVERED_FILE = "test_covered.py"
COVERAGE_COVERED_SOURCE = """\
import unittest

import subject


class CoveredTest(unittest.TestCase):
    def test_passes(self):
        self.assertEqual(subject.VALUE, 1)
"""
COVERAGE_SKIP_REPORT_MESSAGE = "Skipping coverage XML and report (COVERAGE_SKIP_REPORT=1)."
#: Serial and concurrent are separate paths through sweep_python_test_files.
JOB_COUNTS = (1, 2)
#: Printed by the probe target below so the test can read `$failed` back.
FAILED_MARKER = "SWEEP-FAILED:"
#: Printed by the lists target below, one list per line.
FILES_MARKER = "SWEEP-FILES:"
DIRS_MARKER = "SWEEP-DIRS:"
SWEEP_TIMEOUT_SECONDS = 300


def _has_coverage():
    """Whether `make coverage` can get past `coverage run` at all.

    Asked of `python3` by subprocess rather than with an import, because that
    is the interpreter the Makefile invokes -- this test may be running under
    a different one.

    Everything above needs only make and python3, so those cases run anywhere
    the agent image does, with nothing installed. The coverage cases below need
    the package too. Without this they do not fail honestly
    there: the strict case asserts a non-zero exit and gets one from the
    missing package rather than from the gate, so it passes while testing
    nothing. The `test-shard` jobs install requirements-test.txt; they run the
    sweeps whose verdicts the required check joins, and these must not skip
    there.
    """
    return (
        subprocess.run(
            ["python3", "-m", "coverage", "--version"],
            capture_output=True,
        ).returncode
        == 0
    )


@contextlib.contextmanager
def fixture_files():
    """Write the green and red fixtures and yield their absolute paths.

    Outside the repository on purpose. `scripts/test_test_discovery.py` walks
    the tree for test_*.py files and now runs concurrently with this module,
    so a fixture under the repository root would be, for as long as the case
    lasts, a test directory no glob reaches -- and that test would be right to
    fail on it. The sweep takes any path it can `cd` to the directory of, so
    an absolute one outside the tree is as good as a relative one inside it.
    """
    with tempfile.TemporaryDirectory() as out:
        green = os.path.join(out, GREEN_FILE)
        red = os.path.join(out, RED_FILE)
        pathlib.Path(green).write_text(GREEN_SOURCE)
        pathlib.Path(red).write_text(RED_SOURCE)
        yield green, red


#: A target that runs the sweep over a trivial command and reports the one
#: thing the macro promises its callers: what `$failed` holds afterwards. The
#: command is `true`, so the only way a file fails is the worker's `cd`.
PROBE_MAKEFILE = f"""\
include Makefile
sweep-probe:
\t@$(call sweep_python_test_files,true) >/dev/null; echo "{FAILED_MARKER}[$$failed]"
"""

#: The same probe over the real discovery command, with the captured blocks
#: left on stdout, for the cases about what one file's failure does to another.
DISCOVER_MAKEFILE = f"""\
include Makefile
sweep-probe:
\t@$(call sweep_python_test_files,python3 -m unittest discover); echo "{FAILED_MARKER}[$$failed]"
"""

#: Markers for the run-order cases, in the same shape as the two above.
ORDER_MARKER = "SWEEP-ORDER:"
#: Seconds for the durations fixtures: longer than the weight of a file with
#: no entry, so a file given them runs before one that has none.
LONG_SECONDS = 30
LONGER_SECONDS = 60
#: A path no glob reaches, for a durations entry whose file is gone.
GONE_FILE = "tests/test_gone.py"
#: The checked-in durations, and how one of its lines splits.
DURATIONS_FILE = "scripts/python_test_durations.tsv"
DURATIONS_SEPARATOR = "\t"
DURATIONS_COMMENT = "#"

#: Prints both lists as make expands them, for the derivation case.
LISTS_MAKEFILE = f"""\
include Makefile
sweep-lists:
\t@echo "{FILES_MARKER}$(PYTHON_TEST_FILES)"; echo "{DIRS_MARKER}$(PYTHON_TEST_DIRS)"
"""

#: Prints the run order beside the list it is built from.
ORDER_MAKEFILE = f"""\
include Makefile
sweep-order:
\t@echo "{FILES_MARKER}$(PYTHON_TEST_FILES)"; echo "{ORDER_MARKER}$(PYTHON_TEST_SHARD_ORDER)"
"""

#: The verdict probe with the sweep's own output kept, for the case that reads
#: the order the workers finished in off the per-file `ok` lines.
ORDER_PROBE_MAKEFILE = f"""\
include Makefile
sweep-probe:
\t@$(call sweep_python_test_files,true); echo "{FAILED_MARKER}[$$failed]"
"""


def _run_make(args, cwd=None, extra_env=None):
    return run_make(args, timeout=SWEEP_TIMEOUT_SECONDS, cwd=cwd, extra_env=extra_env)


def _with_wrapper(makefile, target, args, cwd=None, extra_env=None):
    """Run `target` from a wrapper makefile that includes the repository's.

    From another `cwd`, both that include and the Makefile's own `include
    tags.env` are resolved relative to the working directory, so `-I` points
    them at the repository.
    """
    with tempfile.NamedTemporaryFile("w", suffix=".mk", delete=False) as wrapper:
        wrapper.write(makefile)
        wrapper_path = wrapper.name
    try:
        return run_make(
            ["-I", str(REPO_ROOT), "-f", wrapper_path, target, *args],
            timeout=SWEEP_TIMEOUT_SECONDS,
            cwd=cwd,
            extra_env=extra_env,
        )
    finally:
        os.unlink(wrapper_path)


def _failed(stdout):
    """What the probe's marker line says `$failed` held; None if it never printed."""
    marker = [ln for ln in stdout.splitlines() if ln.startswith(FAILED_MARKER)]
    return marker[-1][len(FAILED_MARKER) :].strip("[]") if marker else None


def sweep(files, jobs, makefile=PROBE_MAKEFILE):
    """Run the macro over `files`, returning (completed process, `$failed`)."""
    done = _with_wrapper(
        makefile,
        "sweep-probe",
        [f"PYTHON_TEST_FILES={' '.join(files)}", f"PYTHON_TEST_JOBS={jobs}"],
    )
    return done, _failed(done.stdout)


def _refuse_dirs_override(green):
    """`make test-python` with the old override typed in, over one green file.

    One green file so that, were the guard missing, the run would end in a
    second on a passing sweep rather than after a run of the whole tree.
    """
    return _run_make(
        [
            "test-python",
            DIRS_OVERRIDE,
            f"PYTHON_TEST_FILES={green}",
            NO_PREFLIGHT,
        ]
    )


def _block(stdout, path):
    """The captured output printed under `==> path`, up to the next header.

    The probe's own marker line is cut off too. It follows the last block, and
    `FAILED` is a substring of it, so a block that ran to the end of stdout would
    satisfy an assertion about a red shard whatever the shard printed.
    """
    after = stdout.split(f"==> {path}\n", 1)[1]
    block = after.split("\n==> ", 1)[0]
    return block.split(f"\n{FAILED_MARKER}", 1)[0]


def _marked(stdout, marker):
    """The words on the last line that starts with `marker`; [] if none did."""
    lines = [ln for ln in stdout.splitlines() if ln.startswith(marker)]
    return lines[-1][len(marker) :].split() if lines else []


def _order_lists(args=()):
    """(PYTHON_TEST_FILES, PYTHON_TEST_SHARD_ORDER of the whole sweep) as make expands them."""
    done = _with_wrapper(ORDER_MAKEFILE, "sweep-order", list(args))
    return _marked(done.stdout, FILES_MARKER), _marked(done.stdout, ORDER_MARKER)


@contextlib.contextmanager
def durations(seconds_by_file):
    """Write a durations file and yield the make argument that names it."""
    with tempfile.TemporaryDirectory() as out:
        path = pathlib.Path(out, "durations.tsv")
        lines = (f"{seconds}{DURATIONS_SEPARATOR}{name}\n" for name, seconds in seconds_by_file.items())
        path.write_text("".join(lines))
        yield f"PYTHON_TEST_DURATIONS={path}"


class RunOrderTest(unittest.TestCase):
    """The workers take the long files first, by their recorded seconds.

    xargs hands files out in feed order, so a 180 s file that sorts late by
    path ran alone at the end while the other workers idled. The Makefile
    feeds the files longest first, from a durations file. What can go wrong
    from here is quiet: a change to the feed sends the workers a different
    list than the one the output loop prints, and a file runs twice or not at
    all; or the durations stop reaching the order, and the sweep is back to
    path order with no message.
    """

    def test_the_run_order_is_a_permutation_of_the_sweep(self):
        files, order = _order_lists()
        self.assertTrue(files)
        self.assertEqual(sorted(order), sorted(files), "the run order is not a permutation of PYTHON_TEST_FILES")
        self.assertEqual(len(order), len(set(order)), "a file appears twice in the run order")

    def test_the_checked_in_durations_reach_the_run_order(self):
        # The longest recorded file does not sort first by path, so a feed
        # that ignored the durations file would fail here.
        files, order = _order_lists()
        recorded = {}
        for line in (REPO_ROOT / DURATIONS_FILE).read_text().splitlines():
            if line and not line.startswith(DURATIONS_COMMENT):
                seconds, name = line.split(DURATIONS_SEPARATOR)
                recorded[name] = float(seconds)
        in_sweep = [name for name in recorded if name in files]
        self.assertTrue(in_sweep, "no recorded duration names a file the sweep reaches")
        longest = max(recorded[name] for name in in_sweep)
        self.assertEqual(recorded.get(order[0]), longest)
        self.assertNotEqual(order[0], files[0])

    def test_a_longer_file_runs_before_a_shorter_one_and_both_before_a_file_with_no_entry(self):
        with fixture_files() as (green, red):
            listed = [ABSENT_FILE, green, red]
            with durations({green: LONG_SECONDS, red: LONGER_SECONDS}) as recorded:
                _, order = _order_lists([f"PYTHON_TEST_FILES={' '.join(listed)}", recorded])
        self.assertEqual(order, [red, green, ABSENT_FILE])

    def test_a_narrowed_run_order_holds_only_the_files_named(self):
        # A run narrowed on the command line must not grow back to the files
        # the durations name.
        _, whole = _order_lists()
        with fixture_files() as (green, _red):
            _, order = _order_lists([f"PYTHON_TEST_FILES={green} {whole[0]}"])
        self.assertEqual(order, [whole[0], green])

    def test_a_duration_for_a_file_not_in_the_sweep_is_not_run(self):
        # A test that moved or was deleted leaves its entry behind until the
        # durations are next recorded. The entry must not put the file back.
        with fixture_files() as (green, _red):
            with durations({GONE_FILE: LONGER_SECONDS}) as recorded:
                _, order = _order_lists([f"PYTHON_TEST_FILES={green}", recorded])
        self.assertEqual(order, [green])

    def test_a_percent_in_the_override_is_a_word_to_run_not_a_pattern_to_match(self):
        # make reads `%` in a $(filter) pattern as a wildcard. The caller's
        # list must only ever be text, or a typed `tests/%` would pull every
        # file under tests/ into the feed while the output loop, which walks
        # PYTHON_TEST_FILES, printed none of their blocks.
        _, order = _order_lists(["PYTHON_TEST_FILES=tests/%"])
        self.assertEqual(order, ["tests/%"])

    def test_the_workers_take_files_in_run_order_and_the_blocks_stay_in_list_order(self):
        # One worker, so the `ok` lines come out in feed order. The listed
        # order puts the green fixture first; the feed puts the red one first,
        # the longer by its recorded seconds; the printed blocks follow the
        # list, not the feed. The command is `true`, so both read ok.
        with fixture_files() as (green, red):
            with durations({red: LONG_SECONDS}) as recorded:
                done = _with_wrapper(
                    ORDER_PROBE_MAKEFILE,
                    "sweep-probe",
                    [f"PYTHON_TEST_FILES={green} {red}", "PYTHON_TEST_JOBS=1", recorded],
                )
            finished = [ln.split()[-1] for ln in done.stdout.splitlines() if ln.strip().startswith("ok ")]
            headers = [ln[len("==> ") :] for ln in done.stdout.splitlines() if ln.startswith("==> ")]
        self.assertEqual(_failed(done.stdout), "")
        self.assertEqual(finished, [red, green])
        self.assertEqual(headers, [green, red])


class SweepVerdictTest(unittest.TestCase):
    def test_a_failing_file_is_named_in_failed(self):
        with fixture_files() as (green, _):
            for jobs in JOB_COUNTS:
                with self.subTest(jobs=jobs):
                    done, failed = sweep([green, MISSING_FILE], jobs)
                    self.assertEqual(MISSING_FILE, failed, done.stdout + done.stderr)

    def test_a_clean_sweep_leaves_failed_empty(self):
        # The other direction, so the test above cannot pass by the macro
        # reporting everything as failed.
        with fixture_files() as (green, _):
            for jobs in JOB_COUNTS:
                with self.subTest(jobs=jobs):
                    done, failed = sweep([green], jobs)
                    self.assertEqual("", failed, done.stdout + done.stderr)

    def test_every_file_runs_even_after_one_fails(self):
        # The property the sequential loop had and the sweep had to re-earn: one
        # failure must not stop the files after it. A `set -e` regression
        # here would hide whole suites behind a familiar-looking red run.
        with fixture_files() as (green, _):
            done, _ = sweep([MISSING_FILE, green], max(JOB_COUNTS))
            self.assertIn(f"==> {green}", done.stdout)
            self.assertIn(f"==> {MISSING_FILE}", done.stdout)

    def test_a_file_beside_a_failing_one_still_gets_its_own_block(self):
        # Sharding by file rather than by directory is the whole point of the
        # macro, and this is the property it has to deliver: two files in one
        # directory are two shards. The failing one is named alone in
        # `$failed`, and its sibling's block shows the one test it collected,
        # not the failing file's -- so `-p <name>` reached the discovery
        # command and narrowed it to the file.
        with fixture_files() as (green, red):
            done, failed = sweep([green, red], max(JOB_COUNTS), DISCOVER_MAKEFILE)
            self.assertEqual(red, failed, done.stdout + done.stderr)
            green_block = _block(done.stdout, green)
            self.assertIn("Ran 1 test", green_block)
            self.assertIn("OK", green_block)
            red_block = _block(done.stdout, red)
            self.assertIn("Ran 1 test", red_block)
            self.assertIn("FAILED (failures=1)", red_block)

    def test_a_path_that_is_not_a_file_is_named_in_failed(self):
        # A directory, or a file that is not there, must not read green. Rooted
        # at its dirname with its basename as the pattern, either collects
        # nothing, and Python 3.11 exits 0 on an empty collection -- so the
        # worker refuses the path before discovery runs and says why in the
        # block. The directory is the old `PYTHON_TEST_DIRS=tests/` habit typed
        # onto the new variable; the absent file is the shape a failing `cd`
        # would never catch.
        with fixture_files() as (green, _):
            directory = os.path.dirname(green)
            for path in (directory, os.path.join(directory, ABSENT_FILE)):
                with self.subTest(path=path):
                    done, failed = sweep([green, path], max(JOB_COUNTS), DISCOVER_MAKEFILE)
                    self.assertEqual(path, failed, done.stdout + done.stderr)
                    self.assertIn("not a file", _block(done.stdout, path))


class DerivedDirectoriesTest(unittest.TestCase):
    def test_python_test_dirs_is_the_parents_of_python_test_files(self):
        # PYTHON_TEST_DIRS is derived from PYTHON_TEST_FILES now, and
        # scripts/test_test_discovery.py still reads the derived list to
        # decide whether every test directory is reached. This pins the
        # derivation, so that test keeps meaning what it says.
        done = _with_wrapper(LISTS_MAKEFILE, "sweep-lists", [])
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        lines = dict(
            ln.split(":", 1) for ln in done.stdout.splitlines() if ln.startswith("SWEEP-")
        )
        files = lines[FILES_MARKER.rstrip(":")].split()
        dirs = {d.rstrip("/") for d in lines[DIRS_MARKER.rstrip(":")].split()}
        self.assertTrue(files, "PYTHON_TEST_FILES expanded to nothing")
        self.assertEqual({posixpath.dirname(f) for f in files}, dirs)

    def test_a_command_line_python_test_dirs_is_refused(self):
        # Derived means not an input. A command-line value would still beat the
        # derivation, so the discovery test's wrapper would print it as the
        # whole list while the sweep, which reads only PYTHON_TEST_FILES, ran
        # every file: the caller asked for one directory and paid for the
        # tree. Make refuses it at parse time, before any target runs, naming
        # the variable that does narrow a run.
        with fixture_files() as (green, _):
            done = _refuse_dirs_override(green)
        self.assertNotEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("PYTHON_TEST_FILES", done.stderr)
        self.assertNotIn("==> ", done.stdout)

    def test_the_refusals_example_runs_when_pasted_into_make(self):
        # The refusal is read by someone about to type the next command, and
        # its example has to survive being pasted into it. `$(ls ...)` did
        # not: with two or more matches and a pipe for stdout, ls prints one
        # path per line, the variable arrives holding newlines, and make ends a
        # recipe command at each one -- the first line of test-python became an
        # unterminated `if [ -z "tests/test_a.py` and the target stopped on a
        # shell syntax error that named neither variable. So the example is
        # read back out of the refusal, expanded by a shell in a directory
        # where its glob matches two files, and handed to the macro as the one
        # argument the pasted command line would hand it.
        with fixture_files() as (green, _):
            example = EXAMPLE_PATTERN.search(_refuse_dirs_override(green).stderr)
        self.assertIsNotNone(example, "the refusal no longer shows an example")
        with tempfile.TemporaryDirectory() as out:
            os.mkdir(os.path.join(out, EXAMPLE_DIR))
            for name in EXAMPLE_FILES:
                pathlib.Path(out, EXAMPLE_DIR, name).write_text(GREEN_SOURCE)
            value = subprocess.run(
                ["sh", "-c", EXPAND_ASSIGNMENT, "_", example.group(0)],
                cwd=out,
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            done = _with_wrapper(
                PROBE_MAKEFILE,
                "sweep-probe",
                [f"PYTHON_TEST_FILES={value}", f"PYTHON_TEST_JOBS={max(JOB_COUNTS)}"],
                cwd=out,
            )
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertEqual("", _failed(done.stdout), done.stdout)
        for name in EXAMPLE_FILES:
            self.assertIn(f"==> {posixpath.join(EXAMPLE_DIR, name)}", done.stdout)


class TestPythonExitStatusTest(unittest.TestCase):
    def test_the_target_exits_non_zero_when_a_file_fails(self):
        # The one end-to-end case: `$failed` is only worth setting if the caller
        # acts on it, and a sweep that reports correctly into a target that
        # swallows the result is the same green-on-red as no sweep at all.
        # ImportPreflightTest covers PYTHON_TEST_IMPORTS separately.
        with fixture_files() as (green, _):
            done = _run_make(
                [
                    "test-python",
                    f"PYTHON_TEST_FILES={green} {MISSING_FILE}",
                    f"PYTHON_TEST_JOBS={max(JOB_COUNTS)}",
                    NO_PREFLIGHT,
                ]
            )
            self.assertNotEqual(0, done.returncode, done.stdout + done.stderr)
            named = done.stdout.split("Failing test files:")[-1]
            self.assertIn(MISSING_FILE, named)
            # And the real discovery command, pattern appended, ran the green
            # file rather than failing it: a `-p` that did not reach the command
            # would collect every test_*.py around the fixture or none.
            self.assertNotIn(green, named)


@unittest.skipUnless(_has_coverage(), "the coverage package is not installed")
class CoverageStrictTest(unittest.TestCase):
    """`make coverage COVERAGE_STRICT=1` turns the same `$failed` into an exit,
    and `COVERAGE_SKIP_REPORT=1` skips per-shard XML/text reporting while
    leaving the combined `.coverage` and `failed-files.txt` intact.

    The argument is TestPythonExitStatusTest's, for the other caller of the
    sweep. It matters more here: `coverage` is the target CI's shard jobs run,
    and the target tolerates a failing file by default -- it is the meter, and
    one red file must not hide the number for the rest. Strict mode is the only
    thing making a red suite a red check, so an unnoticed regression in it
    reports success on failing tests.

    Each run points `COVERAGE_ROOT` at a temporary one-module fixture directory
    outside the repository so `coverage xml` and `coverage report` run in full
    without walking the whole repository.
    """

    @contextlib.contextmanager
    def _coverage(self, strict, skip_report=None, extra_env=None):
        # Every output path is redirected into a temp directory. tests/ is a
        # PYTHON_TEST_DIR, so under CI this runs *inside* `make coverage`, and
        # with the defaults the nested run's `rm -rf` would delete the outer
        # run's data mid-sweep.
        #
        # Under the repository root, and COVERAGE_DIR passed relative to it,
        # because the target composes `$(CURDIR)/$(COVERAGE_DIR)`: an absolute
        # path there is concatenated rather than used, so /tmp/x becomes
        # <repo>/tmp/x and the data lands in the working tree. It does that
        # quietly -- the run still passes.
        with tempfile.TemporaryDirectory(dir=REPO_ROOT) as out, tempfile.TemporaryDirectory() as src:
            subject = pathlib.Path(src, COVERAGE_SUBJECT_FILE)
            covered = pathlib.Path(src, COVERAGE_COVERED_FILE)
            subject.write_text(COVERAGE_SUBJECT_SOURCE, encoding="utf-8")
            covered.write_text(COVERAGE_COVERED_SOURCE, encoding="utf-8")
            out_path = pathlib.Path(out)
            relative = out_path.relative_to(REPO_ROOT)
            args = [
                "coverage",
                f"PYTHON_TEST_FILES={covered} {MISSING_FILE}",
                f"PYTHON_TEST_JOBS={max(JOB_COUNTS)}",
                f"COVERAGE_ROOT={src}",
                f"COVERAGE_STRICT={strict}",
                "COVERAGE_SKIP_GO=1",
                NO_PREFLIGHT,
                f"COVERAGE_DIR={relative}/data",
                f"COVERAGE_XML={out}/coverage.xml",
                f"COVERAGE_GO_XML={out}/coverage-go.xml",
            ]
            if skip_report is not None:
                args.append(f"COVERAGE_SKIP_REPORT={skip_report}")
            yield str(covered), out_path, _run_make(args, extra_env=extra_env)

    def test_strict_fails_when_a_file_fails(self):
        # Matches CI's shard invocation: strict mode with COVERAGE_SKIP_REPORT
        # set in the process environment (so a regression from `?=` to `:=` in
        # the Makefile is caught). The combined `.coverage` and
        # `failed-files.txt` must still be written for `coverage-merge`, while
        # `coverage.xml` and `TOTAL` are omitted.
        with self._coverage(1, extra_env={"COVERAGE_SKIP_REPORT": "1"}) as (_, out, done):
            self.assertNotEqual(0, done.returncode, done.stdout + done.stderr)
            self.assertIn(MISSING_FILE, done.stdout.split("FAIL (COVERAGE_STRICT=1)")[-1])
            self.assertIn(COVERAGE_SKIP_REPORT_MESSAGE, done.stdout)
            self.assertNotIn("TOTAL", done.stdout)
            self.assertFalse((out / "coverage.xml").exists())
            self.assertTrue((out / "data" / ".coverage").is_file())
            self.assertTrue((out / "data" / "failed-files.txt").is_file())

    def test_the_default_still_reports_the_number_on_a_red_file(self):
        # The other direction. Strict mode is opt-in and reporting stays on by
        # default so a local run against a tree with known-red files still
        # writes coverage.xml and prints a total.
        with self._coverage(0) as (_, out, done):
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)
            self.assertIn("TOTAL", done.stdout)
            self.assertTrue((out / "coverage.xml").is_file())

    def test_a_value_that_is_neither_0_nor_1_is_refused(self):
        # Not guessed. Every truthy-looking spelling reads as "not 1" to the
        # gate, which turns it off silently -- the one failure the flag exists
        # to prevent. Refusing costs a typo'd run; guessing costs the gate.
        with self._coverage("true") as (covered, _, done):
            self.assertNotEqual(0, done.returncode, done.stdout + done.stderr)
            self.assertIn("COVERAGE_STRICT must be 0 or 1", done.stdout)
            # And before the sweep, not after it: validated at the top of the
            # target so a typo does not cost the whole suite first.
            self.assertNotIn(f"==> {covered}", done.stdout)

    def test_a_skip_report_value_that_is_neither_0_nor_1_is_refused(self):
        with self._coverage(0, skip_report="true") as (covered, _, done):
            self.assertNotEqual(0, done.returncode, done.stdout + done.stderr)
            self.assertIn("COVERAGE_SKIP_REPORT must be 0 or 1", done.stdout)
            self.assertNotIn(f"==> {covered}", done.stdout)


#: Marker and probe for the shard cases: the files one shard runs, as make expands them.
SHARD_MARKER = "SWEEP-SHARD:"
SHARD_MAKEFILE = f"""\
include Makefile
sweep-shard:
\t@echo "{SHARD_MARKER}$(PYTHON_TEST_SHARD_ORDER)"
"""
DEFAULT_SHARD_MAKEFILE = f"""\
include Makefile
sweep-shard:
\t@echo "{ORDER_MARKER}$(call python_test_shard_files,1/1)"; echo "{SHARD_MARKER}$(PYTHON_TEST_SHARD_ORDER)"
"""
#: The word a malformed PYTHON_TEST_SHARD expands to, which the worker refuses.
SHARD_BAD = "invalid-PYTHON_TEST_SHARD"
#: The shard counts the partition case splits the real sweep by: two, three,
#: and five, the count of python-tests.yml's matrix when this was written.
SHARD_COUNTS = (2, 3, 5)


def _shard(value, args=()):
    """PYTHON_TEST_SHARD_ORDER for PYTHON_TEST_SHARD=value."""
    done = _with_wrapper(SHARD_MAKEFILE, "sweep-shard", [f"PYTHON_TEST_SHARD={value}", *args])
    return _marked(done.stdout, SHARD_MARKER)


class ShardTest(unittest.TestCase):
    """CI runs the sweep as shards; together they must be the sweep, once.

    A file in no shard never runs and nothing says so; a file in two runs
    twice; a malformed shard that ran nothing would read green. Each of those
    is a quiet way for the required check to stop meaning what it says.
    """

    def test_the_default_shard_is_the_whole_run_order(self):
        done = _with_wrapper(DEFAULT_SHARD_MAKEFILE, "sweep-shard", ["PYTHON_TEST_SHARD=1/1"])
        order = _marked(done.stdout, ORDER_MARKER)
        shard = _marked(done.stdout, SHARD_MARKER)
        self.assertTrue(order)
        self.assertEqual(shard, order)

    def test_the_shards_hold_every_file_of_the_sweep_once(self):
        lines = [
            "include Makefile",
            "sweep-shards:",
            f'\t@echo "{ORDER_MARKER}$(call python_test_shard_files,1/1)"',
        ]
        for count in SHARD_COUNTS:
            for index in range(1, count + 1):
                spec = f"{index}/{count}"
                lines.append(f'\t@echo "{SHARD_MARKER}{spec}:$(call python_test_shard_files,{spec})"')
        done = _with_wrapper("\n".join(lines) + "\n", "sweep-shards", [])
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        order = _marked(done.stdout, ORDER_MARKER)
        self.assertTrue(order)
        for count in SHARD_COUNTS:
            shards = []
            for index in range(1, count + 1):
                shard = _marked(done.stdout, f"{SHARD_MARKER}{index}/{count}:")
                self.assertNotEqual(shard, [SHARD_BAD])
                # A shard keeps the run order: its long files start first too.
                members = set(shard)
                self.assertEqual(shard, [path for path in order if path in members])
                shards.append(shard)
            joined = [path for shard in shards for path in shard]
            with self.subTest(count=count):
                self.assertEqual(sorted(joined), sorted(order), "the shards are not a partition of the run order")
                self.assertEqual(len(joined), len(set(joined)), "a file is in two shards")

    def test_a_malformed_shard_is_a_word_the_worker_refuses(self):
        bad_values = ("0/3", "4/3", "1/0", "x", "1", "2/x", "1/3/9", "1 2/3")
        lines = ["include Makefile", "sweep-bad-shards:"]
        for index, value in enumerate(bad_values):
            lines.append(f'\t@echo "{SHARD_MARKER}{index}:$(call python_test_shard_files,{value})"')
        done = _with_wrapper("\n".join(lines) + "\n", "sweep-bad-shards", [f"PYTHON_TEST_FILES={MALFORMED_SHARD_FILES}"])
        self.assertEqual(0, done.returncode, done.stdout + done.stderr)
        for index, value in enumerate(bad_values):
            with self.subTest(value=value):
                shard = _marked(done.stdout, f"{SHARD_MARKER}{index}:")
                self.assertEqual(shard, [SHARD_BAD])

    def test_a_shard_that_would_get_no_file_is_refused(self):
        # A valid value over a list too short to give this shard a file: the
        # empty shard, not the value check, has to refuse it.
        with fixture_files() as (green, _red):
            shard = _shard("2/3", [f"PYTHON_TEST_FILES={green}"])
        self.assertEqual(shard, [SHARD_BAD])

    def test_a_shard_runs_and_reports_only_its_own_files(self):
        # The recorded seconds put the red file alone in the second of three
        # shards: the longest file goes to the first, the next to the second.
        with fixture_files() as (green, red):
            files = [green, red, MISSING_FILE]
            with durations({green: LONGER_SECONDS, red: LONG_SECONDS}) as recorded:
                done = _with_wrapper(
                    DISCOVER_MAKEFILE,
                    "sweep-probe",
                    [f"PYTHON_TEST_FILES={' '.join(files)}", "PYTHON_TEST_JOBS=2", "PYTHON_TEST_SHARD=2/3", recorded],
                )
        self.assertEqual(_failed(done.stdout), red)
        self.assertIn(f"==> {red}", done.stdout)
        self.assertNotIn(f"==> {green}", done.stdout)
        self.assertNotIn(f"==> {MISSING_FILE}", done.stdout)

    def test_a_test_the_shard_runs_does_not_inherit_the_shard(self):
        """CI sets PYTHON_TEST_SHARD in the environment. Without `unexport`, every
        test that drives the Makefile would shard its own fixtures inside a CI
        shard (the first live run failed so). The probe reads the whole
        environment, MAKEFLAGS included, not only the variable's own line."""
        probe = (
            "include Makefile\n"
            "sweep-probe:\n"
            '\t@$(call sweep_python_test_files,sh -c "env | grep PYTHON_TEST_SHARD ; true" probe)\n'
        )
        with fixture_files() as (green, _red):
            done = _with_wrapper(
                probe,
                "sweep-probe",
                [f"PYTHON_TEST_FILES={green}", "PYTHON_TEST_JOBS=1"],
                extra_env={"PYTHON_TEST_SHARD": "1/1"},
            )
        self.assertIn(f"==> {green}", done.stdout, done.stdout + done.stderr)
        self.assertNotIn("PYTHON_TEST_SHARD", _block(done.stdout, green))

    def test_a_test_the_coverage_sweep_runs_does_not_inherit_skip_report(self):
        """CI sets COVERAGE_SKIP_REPORT in the environment, as it does
        PYTHON_TEST_SHARD. Without `unexport`, swept tests that drive `make
        coverage` would skip reporting by default."""
        probe = (
            "include Makefile\n"
            "sweep-probe:\n"
            '\t@$(call sweep_python_test_files,sh -c "env | grep -E \\"^(COVERAGE_SKIP_REPORT|MAKEFLAGS)=\\" ; true" probe)\n'
        )
        with fixture_files() as (green, _red):
            done = _with_wrapper(
                probe,
                "sweep-probe",
                [f"PYTHON_TEST_FILES={green}", "PYTHON_TEST_JOBS=1"],
                extra_env={"COVERAGE_SKIP_REPORT": "1"},
            )
        self.assertIn(f"==> {green}", done.stdout, done.stdout + done.stderr)
        self.assertNotIn("COVERAGE_SKIP_REPORT", _block(done.stdout, green))

    def test_coverage_merge_refuses_a_strict_value_that_is_neither_0_nor_1(self):
        merge = "include Makefile\nmerge-probe: coverage-merge\n"
        done = _with_wrapper(merge, "merge-probe", ["COVERAGE_STRICT=true", "COVERAGE_SHARD_COUNT=3"])
        self.assertNotEqual(0, done.returncode, done.stdout + done.stderr)
        self.assertIn("COVERAGE_STRICT must be 0 or 1", done.stdout + done.stderr)

    def test_coverage_merge_refuses_missing_shard_data(self):
        """The join fails closed before coverage.py runs: a shard that left no
        directory, no data or no failing-file list reads as red, not green."""
        merge = "include Makefile\nmerge-probe: coverage-merge\n"
        with tempfile.TemporaryDirectory() as tmp:
            dirs = [pathlib.Path(tmp, f"python-coverage-shard-{index}") for index in (1, 2, 3)]
            for shard in dirs:
                shard.mkdir()
                (shard / ".coverage").write_text("")
                (shard / "failed-files.txt").write_text("")
            cases = {
                "a shard directory missing": ([dirs[0], dirs[1]], None),
                "a shard without data": (dirs, dirs[1] / ".coverage"),
                "a shard without its failing-file list": (dirs, dirs[2] / "failed-files.txt"),
            }
            for name, (present, removed) in cases.items():
                with self.subTest(name):
                    if removed is not None:
                        removed.unlink()
                    done = _with_wrapper(
                        merge,
                        "merge-probe",
                        [f"COVERAGE_SHARD_DIRS={' '.join(str(d) for d in present)}", "COVERAGE_SHARD_COUNT=3"],
                    )
                    self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
                    self.assertIn("ERROR:", done.stdout + done.stderr)
                    if removed is not None:
                        removed.write_text("")

    def test_a_malformed_shard_fails_the_sweep(self):
        with fixture_files() as (green, _red):
            done = _with_wrapper(
                PROBE_MAKEFILE,
                "sweep-probe",
                [f"PYTHON_TEST_FILES={green}", "PYTHON_TEST_JOBS=1", "PYTHON_TEST_SHARD=4/3"],
            )
        self.assertEqual(_failed(done.stdout), SHARD_BAD)


class WorkerEnvironmentTest(unittest.TestCase):
    """What the sweep's worker gives each test file besides its command."""

    def test_each_file_runs_with_an_empty_kubeconfig_of_its_own(self):
        """A kubeconfig the shell exports, like the default one, must not be what
        an unstubbed kubectl or helm call in a test reads. Two files get two
        paths, so a context one test writes cannot reach the file beside it."""
        probe = (
            "include Makefile\n"
            "sweep-probe:\n"
            "\t@$(call sweep_python_test_files,sh -c "
            '"echo kubeconfig=$$KUBECONFIG ; test -f $$KUBECONFIG && test ! -s $$KUBECONFIG && echo it-is-empty ; true"'
            " probe)\n"
        )
        with fixture_files() as (green, red), tempfile.NamedTemporaryFile("w") as inherited:
            inherited.write("current-context: a-developers-cluster\n")
            inherited.flush()
            done = _with_wrapper(
                probe,
                "sweep-probe",
                [f"PYTHON_TEST_FILES={green} {red}", "PYTHON_TEST_JOBS=2"],
                extra_env={"KUBECONFIG": inherited.name},
            )
            self.assertNotEqual(pathlib.Path(inherited.name).read_text(), "")
        paths = []
        for file in (green, red):
            self.assertIn(f"==> {file}", done.stdout, done.stdout + done.stderr)
            block = _block(done.stdout, file)
            self.assertIn("it-is-empty", block)
            paths += re.findall(r"^kubeconfig=(.+)$", block, re.MULTILINE)
        self.assertEqual(len(set(paths)), 2, paths)
        self.assertNotIn(inherited.name, paths)


#: What the fixtures below pass to `gcloud`. Not a gcloud command: a call that
#: gets past every stand-in still does nothing.
GCLOUD_FIXTURE_COMMAND = "sweep-fixture"
#: The stand-in's line in a file's block, before the calls it recorded.
GCLOUD_RECORD_HEADER = "gcloud ran with no stub of its own in this file"
#: The names of the fixtures, one test file each.
UNSTUBBED_FILE = "test_gcloud_unstubbed.py"
TOLERANT_FILE = "test_gcloud_tolerant.py"
OWN_STUB_FILE = "test_gcloud_own_stub.py"
MOCKED_FILE = "test_gcloud_mocked.py"
MANY_CALLS_FILE = "test_gcloud_many_calls.py"
SIBLING_FILE = "test_gcloud_sibling.py"
SLOW_TOLERANT_FILE = "test_gcloud_slow_tolerant.py"
#: How long the slow fixture waits before its gcloud call: long against the
#: time that a second worker needs to fail on the folder of the first.
SLOW_FIXTURE_SECONDS = 2
#: How many calls MANY_CALLS_FILE makes: more than the block shows.
MANY_CALLS = 7

UNSTUBBED_SOURCE = f"""\
import subprocess
import unittest


class UnstubbedTest(unittest.TestCase):
    def test_runs_gcloud_and_needs_it_to_succeed(self):
        done = subprocess.run(["gcloud", "{GCLOUD_FIXTURE_COMMAND}", "needs-success"])
        self.assertEqual(0, done.returncode)
"""
TOLERANT_SOURCE = f"""\
import subprocess
import unittest


class TolerantTest(unittest.TestCase):
    def test_runs_gcloud_and_tolerates_its_failure(self):
        done = subprocess.run(["gcloud", "{GCLOUD_FIXTURE_COMMAND}", "tolerated", "--project", "example-project"])
        print(f"returncode={{done.returncode}}")
"""
OWN_STUB_SOURCE = f"""\
import os
import pathlib
import subprocess
import tempfile
import unittest


class OwnStubTest(unittest.TestCase):
    def test_runs_a_gcloud_of_its_own_ahead_on_path(self):
        with tempfile.TemporaryDirectory() as out:
            stub = pathlib.Path(out, "gcloud")
            stub.write_text("#!/bin/sh\\nexit 0\\n")
            stub.chmod(0o755)
            env = dict(os.environ, PATH=out + os.pathsep + os.environ["PATH"])
            done = subprocess.run(["gcloud", "{GCLOUD_FIXTURE_COMMAND}", "own-stub"], env=env)
        self.assertEqual(0, done.returncode)
"""
MOCKED_SOURCE = f"""\
import subprocess
import unittest
from unittest import mock


class MockedTest(unittest.TestCase):
    def test_runs_gcloud_through_a_mock(self):
        with mock.patch("subprocess.run") as run:
            subprocess.run(["gcloud", "{GCLOUD_FIXTURE_COMMAND}", "mocked"])
        run.assert_called_once()
"""
MANY_CALLS_SOURCE = f"""\
import subprocess
import unittest


class ManyCallsTest(unittest.TestCase):
    def test_runs_gcloud_many_times(self):
        for number in range(1, {MANY_CALLS} + 1):
            subprocess.run(["gcloud", "{GCLOUD_FIXTURE_COMMAND}", f"call-{{number}}"])
"""
SIBLING_SOURCE = f"""\
import os
import unittest


class SiblingTest(unittest.TestCase):
    def test_no_other_files_stand_in_folder_is_left(self):
        own = os.environ["PATH"].split(os.pathsep)[0]
        self.assertTrue(own.endswith(".gcloud"), own)
        work = os.path.dirname(own)
        others = sorted(name for name in os.listdir(work) if name.endswith(".gcloud") and os.path.join(work, name) != own)
        self.assertEqual([], others)

    def test_only_a_files_log_holds_the_calls_of_an_earlier_file(self):
        # The record of an earlier file is gone; the lines that its block shows are in its log.
        own = os.environ["PATH"].split(os.pathsep)[0]
        self.assertTrue(own.endswith(".gcloud"), own)
        work = os.path.dirname(own)
        holders = []
        for folder, _, names in os.walk(work):
            for name in names:
                with open(os.path.join(folder, name), "rb") as handle:
                    if b"{GCLOUD_FIXTURE_COMMAND}" in handle.read():
                        holders.append(name)
        self.assertEqual([], [name for name in holders if not name.endswith(".log")])
"""
SLOW_TOLERANT_SOURCE = f"""\
import subprocess
import time
import unittest


class SlowTolerantTest(unittest.TestCase):
    def test_runs_gcloud_after_a_wait_and_tolerates_its_failure(self):
        time.sleep({SLOW_FIXTURE_SECONDS})
        subprocess.run(["gcloud", "{GCLOUD_FIXTURE_COMMAND}", "slow"])
"""
#: Two paths, as (folder, file), that the worker's `tr "/" "_"` turns into one
#: stem, so the two files share one stand-in folder. The sweep's order holds a
#: file one time, so the same path given two times no longer starts two workers.
SAME_STEM_PATHS = (("a", "b_slow.py"), ("a_b", "slow.py"))
GCLOUD_FIXTURES = {
    UNSTUBBED_FILE: UNSTUBBED_SOURCE,
    TOLERANT_FILE: TOLERANT_SOURCE,
    OWN_STUB_FILE: OWN_STUB_SOURCE,
    MOCKED_FILE: MOCKED_SOURCE,
    MANY_CALLS_FILE: MANY_CALLS_SOURCE,
    SIBLING_FILE: SIBLING_SOURCE,
    SLOW_TOLERANT_FILE: SLOW_TOLERANT_SOURCE,
}


@contextlib.contextmanager
def gcloud_fixture_files():
    """Write the gcloud fixtures outside the repository, as `fixture_files` does; yield {name: path}."""
    with tempfile.TemporaryDirectory() as out:
        paths = {}
        for name, source in GCLOUD_FIXTURES.items():
            paths[name] = os.path.join(out, name)
            pathlib.Path(paths[name]).write_text(source)
        yield paths


class GcloudStandInTest(unittest.TestCase):
    """A test that runs `gcloud` with no stub of its own fails its file in the sweep.

    Each file runs with a stand-in `gcloud` first on PATH, in a folder of its
    own. The stand-in records the call and fails; a record that is not empty
    fails the file, also when its tests passed.
    """

    def _sweep(self, names, jobs=max(JOB_COUNTS)):
        with gcloud_fixture_files() as paths:
            files = [paths[name] for name in names]
            done, failed = sweep(files, jobs, DISCOVER_MAKEFILE)
            blocks = {}
            for name, file in zip(names, files):
                self.assertIn(f"==> {file}", done.stdout, done.stdout + done.stderr)
                blocks[name] = _block(done.stdout, file)
            return (failed or "").split(), dict(zip(names, files)), blocks

    def test_a_file_whose_test_needs_gcloud_fails_and_its_block_names_the_call(self):
        failed, files, blocks = self._sweep([UNSTUBBED_FILE])
        self.assertEqual([files[UNSTUBBED_FILE]], failed)
        self.assertIn(GCLOUD_RECORD_HEADER, blocks[UNSTUBBED_FILE])
        self.assertIn(f"gcloud {GCLOUD_FIXTURE_COMMAND} needs-success", blocks[UNSTUBBED_FILE])

    def test_a_file_whose_test_tolerates_the_failure_fails_too(self):
        failed, files, blocks = self._sweep([TOLERANT_FILE])
        block = blocks[TOLERANT_FILE]
        # The file's own test passed: only the record fails it.
        self.assertIn("Ran 1 test", block)
        self.assertIn("\nOK", block)
        self.assertEqual([files[TOLERANT_FILE]], failed)
        self.assertIn(GCLOUD_RECORD_HEADER, block)
        self.assertIn(f"gcloud {GCLOUD_FIXTURE_COMMAND} tolerated --project example-project", block)

    def test_the_stand_in_exits_with_the_code_of_the_module_guard(self):
        _, _, blocks = self._sweep([TOLERANT_FILE])
        self.assertIn(f"returncode={no_live_gcloud.STAND_IN_EXIT_CODE}", blocks[TOLERANT_FILE])

    def test_a_gcloud_of_the_tests_own_and_a_mock_are_not_affected(self):
        failed, _, blocks = self._sweep([OWN_STUB_FILE, MOCKED_FILE])
        self.assertEqual([], failed, blocks)
        for block in blocks.values():
            self.assertIn("\nOK", block)
            self.assertNotIn(GCLOUD_RECORD_HEADER, block)

    def test_a_block_shows_the_first_five_calls_and_the_count(self):
        failed, files, blocks = self._sweep([MANY_CALLS_FILE])
        block = blocks[MANY_CALLS_FILE]
        self.assertEqual([files[MANY_CALLS_FILE]], failed)
        self.assertIn(f"{GCLOUD_RECORD_HEADER}: {MANY_CALLS} call(s).", block)
        shown = re.findall(rf"^\s*gcloud {GCLOUD_FIXTURE_COMMAND} (call-\d+)$", block, re.MULTILINE)
        self.assertEqual([f"call-{number}" for number in range(1, no_live_gcloud.REPORTED_CALLS + 1)], shown)

    def test_each_file_has_a_record_of_its_own(self):
        for jobs in JOB_COUNTS:
            with self.subTest(jobs=jobs):
                failed, files, blocks = self._sweep([UNSTUBBED_FILE, TOLERANT_FILE, MOCKED_FILE], jobs)
                self.assertEqual(sorted([files[UNSTUBBED_FILE], files[TOLERANT_FILE]]), sorted(failed))
                self.assertIn("needs-success", blocks[UNSTUBBED_FILE])
                self.assertNotIn("tolerated", blocks[UNSTUBBED_FILE])
                self.assertIn("tolerated", blocks[TOLERANT_FILE])
                self.assertNotIn("needs-success", blocks[TOLERANT_FILE])
                self.assertNotIn(GCLOUD_RECORD_HEADER, blocks[MOCKED_FILE])

    def test_a_files_folder_and_record_are_gone_when_the_next_file_runs(self):
        # One worker, so the files run one after the other, in list order. The
        # last file looks in the sweep's work folder for another file's folder.
        for first in (TOLERANT_FILE, UNSTUBBED_FILE, MOCKED_FILE):
            with self.subTest(first=first):
                failed, files, blocks = self._sweep([first, SIBLING_FILE], jobs=1)
                self.assertIn("\nOK", blocks[SIBLING_FILE])
                self.assertNotIn(files[SIBLING_FILE], failed)

    def test_a_second_file_with_the_same_stem_does_not_remove_the_stand_in_of_the_first(self):
        # Two files with one stem and two workers: one worker makes the folder,
        # the other cannot and stops at once. The first one's test runs gcloud
        # after that, and must still get the stand-in.
        with tempfile.TemporaryDirectory() as out:
            files = []
            for folder, name in SAME_STEM_PATHS:
                os.mkdir(os.path.join(out, folder))
                files.append(os.path.join(out, folder, name))
                pathlib.Path(files[-1]).write_text(SLOW_TOLERANT_SOURCE)
            self.assertEqual(1, len({file.replace("/", "_") for file in files}))
            done, failed = sweep(files, 2, DISCOVER_MAKEFILE)
            self.assertEqual(sorted(files), sorted((failed or "").split()), done.stdout + done.stderr)
            block = _block(done.stdout, files[0])
            self.assertIn(GCLOUD_RECORD_HEADER, block)
            self.assertIn(f"gcloud {GCLOUD_FIXTURE_COMMAND} slow", block)


#: Linux's limit on one argument to exec, MAX_ARG_STRLEN: 32 pages of 4 KiB.
#: make hands each recipe line to `sh -c` as one argument, so a line longer
#: than this never starts.
EXEC_ARGUMENT_LIMIT = 32 * 4096
#: Ceiling on any default sweep recipe line. Default runs expand
#: PYTHON_TEST_GLOBS in the shell rather than interpolating PYTHON_TEST_FILES,
#: so recipe lines stay constant-size (~5 KiB); 16 KiB leaves headroom for the
#: shell wrapper while catching any regression that puts the expanded file list
#: back into `sh -c`.
RECIPE_LINE_BUDGET = 16_384


def _logical_recipe_lines(target):
    """The recipe lines `make -n <target>` would run, joined as `sh -c` gets them.

    make passes a backslash-continued recipe line to the shell whole, so the
    physical lines `-n` prints are joined back up at each trailing backslash.
    """
    done = _run_make(["-n", target])
    if done.returncode != 0:
        raise AssertionError(f"make -n {target} failed:\n{done.stderr}")
    lines, current = [], ""
    for physical in done.stdout.split("\n"):
        current += physical + "\n"
        if not physical.endswith("\\"):
            lines.append(current)
            current = ""
    return lines


class RecipeLengthTest(unittest.TestCase):
    """No sweep recipe line comes near the kernel's limit on one argument.

    The agent-image job went red on main with `make: /bin/sh: Argument list
    too long` when the sweep reached 984 files: the macro wrote the list out
    three times, and the line passed 128 KiB. Nothing in the suite measured it,
    so the first sign was the push run after the merge that crossed it.
    """

    def test_every_sweep_recipe_line_stays_under_the_budget(self):
        self.assertLess(RECIPE_LINE_BUDGET, EXEC_ARGUMENT_LIMIT)
        for target in ("test-python", "coverage", "python-test-durations-compare"):
            longest = max(len(line.encode()) for line in _logical_recipe_lines(target))
            with self.subTest(target=target):
                self.assertLess(
                    longest,
                    RECIPE_LINE_BUDGET,
                    f"a `make {target}` recipe line is {longest} bytes; Linux refuses one argument over "
                    f"{EXEC_ARGUMENT_LIMIT}, so keep the expanded file list out of the recipe line",
                )

    def test_sweep_invokes_the_shard_script_once_and_dry_run_invokes_it_never(self):
        with tempfile.TemporaryDirectory() as out, fixture_files() as (green, _):
            calls_log = pathlib.Path(out, "calls")
            stub = pathlib.Path(out, "shards.py")
            real = REPO_ROOT / "scripts" / "python_test_shards.py"
            stub.write_text(
                "import os, sys\n"
                f"with open({str(calls_log)!r}, 'a', encoding='utf-8') as fh:\n"
                "    fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
                f"os.execv(sys.executable, [sys.executable, {str(real)!r}, *sys.argv[1:]])\n",
                encoding="utf-8",
            )
            for target in ("test-python", "coverage"):
                dry = _run_make(["-n", target, f"PYTHON_TEST_SHARDS_SCRIPT={stub}"])
                self.assertEqual(dry.returncode, 0, dry.stderr)
                self.assertFalse(calls_log.exists(), f"{target}: {calls_log.read_text() if calls_log.exists() else ''}")
            live = _with_wrapper(
                PROBE_MAKEFILE,
                "sweep-probe",
                [f"PYTHON_TEST_FILES={green}", "PYTHON_TEST_JOBS=1", f"PYTHON_TEST_SHARDS_SCRIPT={stub}"],
            )
            self.assertEqual(live.returncode, 0, live.stdout + live.stderr)
            self.assertEqual(_failed(live.stdout), "")
            self.assertEqual(len(calls_log.read_text(encoding="utf-8").splitlines()), 1)

    def test_shard_script_failure_falls_back_to_bad_word_and_discards_partial_output(self):
        with tempfile.TemporaryDirectory() as out, fixture_files() as (green, _):
            stub = pathlib.Path(out, "shards_fail.py")
            stub.write_text(f"import sys\nprint({green!r}, flush=True)\nsys.exit(2)\n", encoding="utf-8")
            done = _with_wrapper(
                ORDER_PROBE_MAKEFILE,
                "sweep-probe",
                [f"PYTHON_TEST_FILES={green}", "PYTHON_TEST_JOBS=1", f"PYTHON_TEST_SHARDS_SCRIPT={stub}"],
            )
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(_failed(done.stdout), SHARD_BAD)
            self.assertNotIn(f"==> {green}", done.stdout)

    def test_shard_script_empty_stdout_fails_the_sweep(self):
        with tempfile.TemporaryDirectory() as out, fixture_files() as (green, _):
            stub = pathlib.Path(out, "shards_empty.py")
            stub.write_text("pass\n", encoding="utf-8")
            done = _with_wrapper(
                PROBE_MAKEFILE,
                "sweep-probe",
                [f"PYTHON_TEST_FILES={green}", "PYTHON_TEST_JOBS=1", f"PYTHON_TEST_SHARDS_SCRIPT={stub}"],
            )
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("could not write the shard's file list", done.stdout)

    def test_report_list_rejects_unlisted_shard_entry_even_with_duplicates(self):
        with tempfile.TemporaryDirectory() as out, fixture_files() as (green, red):
            # `all.list` has two copies of `green`; `shard.list` returns `green` and
            # unlisted `red` (same line count, 2 == 2), so only true set inclusion fails.
            stub = pathlib.Path(out, "shards_extra.py")
            stub.write_text(f"print({green!r})\nprint({red!r})\n", encoding="utf-8")
            done = _with_wrapper(
                PROBE_MAKEFILE,
                "sweep-probe",
                [f"PYTHON_TEST_FILES={green} {green}", "PYTHON_TEST_JOBS=1", f"PYTHON_TEST_SHARDS_SCRIPT={stub}"],
            )
            self.assertNotEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("could not build the shard's report list", done.stdout)

    def test_default_glob_emission_matches_python_test_files(self):
        emit = (
            "include Makefile\n"
            "emit:\n"
            "\t@{ $(python_test_emit_files); }\n"
        )
        emitted = _with_wrapper(emit, "emit", [])
        self.assertEqual(emitted.returncode, 0, emitted.stderr)
        listed, _ = _order_lists()
        self.assertEqual(emitted.stdout.splitlines(), listed)

    def test_wrapper_reassignment_of_python_test_files_is_honored(self):
        with fixture_files() as (green, red):
            # Reverse order (`red green`) so unsorted list order is also exercised.
            wrapper = (
                "include Makefile\n"
                f"PYTHON_TEST_FILES := {red} {green}\n"
                "sweep-probe:\n"
                f'\t@$(call sweep_python_test_files,true); echo "{FAILED_MARKER}[$$failed]"\n'
            )
            done = _with_wrapper(wrapper, "sweep-probe", ["PYTHON_TEST_JOBS=1"])
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertEqual(_failed(done.stdout), "")
            headers = [ln[len("==> ") :] for ln in done.stdout.splitlines() if ln.startswith("==> ")]
            self.assertEqual(headers, [red, green])


class ImportPreflightTest(unittest.TestCase):
    """`python_test_probe_imports` checks PYTHON_TEST_IMPORTS in one process."""

    def test_missing_noisy_and_system_exit_imports(self):
        with tempfile.TemporaryDirectory() as mods, fixture_files() as (green, _):
            pathlib.Path(mods, "probe_noisy.py").write_text(
                "import sys\nprint('PROBE_NOISE_OUT')\nprint('PROBE_NOISE_ERR', file=sys.stderr)\n",
                encoding="utf-8",
            )
            pathlib.Path(mods, "probe_exit0.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            pathlib.Path(mods, "probe_exit_none.py").write_text("import sys\nsys.exit()\n", encoding="utf-8")
            pathlib.Path(mods, "probe_exit1.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
            done = run_make(
                [
                    "test-python",
                    f"PYTHON_TEST_FILES={green} {MISSING_FILE}",
                    "PYTHON_TEST_IMPORTS=sys probe_noisy probe_exit0 probe_exit_none probe_exit1 probe_absent_mod",
                    "PYTHON_TEST_JOBS=1",
                ],
                timeout=SWEEP_TIMEOUT_SECONDS,
                extra_env={"PYTHONPATH": mods},
            )
            self.assertNotEqual(done.returncode, 0)
            self.assertNotIn("PROBE_NOISE", done.stdout + done.stderr)
            self.assertIn(
                "Warning: missing third-party imports: probe_exit1 probe_absent_mod\n",
                done.stdout,
            )
            self.assertIn(
                "Missing third-party imports: probe_exit1 probe_absent_mod -- run: make test-python-deps",
                done.stdout,
            )

    def test_abnormal_probe_exit_warns_instead_of_silent_empty(self):
        with tempfile.TemporaryDirectory() as mods, fixture_files() as (green, _):
            pathlib.Path(mods, "probe_crash.py").write_text("import os\nos._exit(1)\n", encoding="utf-8")
            done = run_make(
                [
                    "test-python",
                    f"PYTHON_TEST_FILES={green} {MISSING_FILE}",
                    "PYTHON_TEST_IMPORTS=probe_crash",
                    "PYTHON_TEST_JOBS=1",
                ],
                timeout=SWEEP_TIMEOUT_SECONDS,
                extra_env={"PYTHONPATH": mods},
            )
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("Warning: import preflight exited abnormally (status 1)", done.stdout)
            self.assertIn("Import preflight exited abnormally (status 1) -- run: make test-python-deps", done.stdout)


if __name__ == "__main__":
    unittest.main()

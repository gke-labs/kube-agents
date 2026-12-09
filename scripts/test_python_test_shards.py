#!/usr/bin/env python3
"""Tests for scripts/python_test_shards.py.

The script decides which shard job runs each Python test file. A file it
leaves out of every shard never runs and the required check stays green, so
the cases here hold the split to a partition for every input class: recorded
and unrecorded files, a stale entry, a repeated file, more shards than files,
and a malformed shard. tests/test_python_test_sweep.py holds the Makefile's
side: what make passes in and does with the answer.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT))

from scripts import python_test_shards as shards  # noqa: E402

SCRIPT = _REPO_ROOT / "scripts" / "python_test_shards.py"
DURATIONS_FILE = _REPO_ROOT / "scripts" / "python_test_durations.tsv"
#: One shard job's log as `gh run view --log` prints it: job, step and
#: timestamp before each line of the sweep's output.
LOG_PREFIX = "Run Python Unit Tests (shard 1/5)\tRun Python unit tests under coverage\t2026-12-04T17:30:00.0000000Z "


def log(*lines: str) -> str:
    return "".join(f"{LOG_PREFIX}{line}\n" for line in lines)


class SplitTest(unittest.TestCase):
    FILES = [f"tests/test_{name}.py" for name in "abcdefghij"]
    DURATIONS = {"tests/test_c.py": 100.0, "tests/test_h.py": 60.0, "tests/test_a.py": 40.0, "tests/test_gone.py": 500.0}

    def test_every_count_holds_each_file_once(self):
        for count in range(1, len(self.FILES) + 3):
            with self.subTest(count=count):
                split = shards.split(self.FILES, self.DURATIONS, count)
                self.assertEqual(len(split), count)
                self.assertEqual(sorted(name for shard in split for name in shard), sorted(self.FILES))

    def test_one_shard_is_the_files_longest_first_then_by_path(self):
        (order,) = shards.split(self.FILES, self.DURATIONS, 1)
        self.assertEqual(order[:3], ["tests/test_c.py", "tests/test_h.py", "tests/test_a.py"])
        self.assertEqual(order[3:], sorted(order[3:]))

    def test_each_shard_keeps_the_longest_first_order(self):
        (order,) = shards.split(self.FILES, self.DURATIONS, 1)
        for shard in shards.split(self.FILES, self.DURATIONS, 3):
            self.assertEqual(shard, [name for name in order if name in shard])

    def test_the_long_files_go_to_different_shards(self):
        split = shards.split(self.FILES, self.DURATIONS, 3)
        self.assertEqual([shard[0] for shard in split], ["tests/test_c.py", "tests/test_h.py", "tests/test_a.py"])

    def test_the_shards_take_about_the_same_time(self):
        # Greedy longest-first: no shard is above the lightest by more than
        # the heaviest file that is not alone in its shard.
        durations = {name: float(seconds) for seconds, name in zip((90, 70, 50, 30, 30, 20, 10, 10, 5, 5), self.FILES)}
        split = shards.split(self.FILES, durations, 3)
        loads = [sum(durations[name] for name in shard) for shard in split]
        self.assertLessEqual(max(loads) - min(loads), 30)

    def test_a_file_with_no_duration_is_still_in_one_shard(self):
        split = shards.split(self.FILES, {}, 4)
        self.assertEqual(sorted(name for shard in split for name in shard), sorted(self.FILES))
        self.assertEqual([len(shard) for shard in split], [3, 3, 2, 2])

    def test_a_duration_for_a_file_not_given_adds_no_file(self):
        split = shards.split(self.FILES, self.DURATIONS, 2)
        self.assertNotIn("tests/test_gone.py", [name for shard in split for name in shard])

    def test_a_file_given_twice_is_in_one_shard_once(self):
        split = shards.split([*self.FILES, self.FILES[0]], self.DURATIONS, 2)
        self.assertEqual(sorted(name for shard in split for name in shard), sorted(self.FILES))

    def test_the_split_does_not_depend_on_the_order_the_files_arrive_in(self):
        self.assertEqual(
            shards.split(self.FILES, self.DURATIONS, 3),
            shards.split(list(reversed(self.FILES)), self.DURATIONS, 3),
        )


class AssignTest(unittest.TestCase):
    FILES = ["tests/test_a.py", "tests/test_b.py"]

    def test_a_shard_is_its_part_of_the_split(self):
        self.assertEqual(shards.assign(self.FILES, {}, "1/2"), ["tests/test_a.py"])
        self.assertEqual(shards.assign(self.FILES, {}, "2/2"), ["tests/test_b.py"])

    def test_a_malformed_shard_is_the_bad_word(self):
        for value in ("", "0/3", "4/3", "1/0", "x", "1", "2/x", "1/3/9", "1 2/3", "01/2", "1/2\n", "-1/2"):
            with self.subTest(value=value):
                self.assertEqual(shards.assign(self.FILES, {}, value), [shards.BAD_SHARD_WORD])

    def test_a_shard_with_no_file_is_the_bad_word(self):
        self.assertEqual(shards.assign(self.FILES, {}, "3/3"), [shards.BAD_SHARD_WORD])
        self.assertEqual(shards.assign([], {}, "1/1"), [shards.BAD_SHARD_WORD])


class RecordTest(unittest.TestCase):
    def test_a_block_gives_its_last_ran_line(self):
        text = log(
            "    ok  tests/test_a.py",
            "==> tests/test_a.py",
            "Ran 3 tests in 1.000s",
            "....",
            "Ran 12 tests in 41.250s",
            "",
            "OK",
            "==> tests/test_b.py",
            "Ran 1 test in 7.600s",
        )
        self.assertEqual(shards.read_log(text), {"tests/test_a.py": 41.25, "tests/test_b.py": 7.6})

    def test_a_raw_log_without_the_job_and_step_reads_the_same(self):
        text = "2026-12-04T17:30:00.0000000Z ==> tests/test_a.py\n2026-12-04T17:30:01.0000000Z Ran 2 tests in 9.000s\n"
        self.assertEqual(shards.read_log(text), {"tests/test_a.py": 9.0})

    def test_a_ran_line_before_any_block_is_not_read(self):
        self.assertEqual(shards.read_log(log("Ran 2 tests in 9.000s")), {})

    def test_the_file_holds_the_median_of_the_logs_and_leaves_out_short_files(self):
        logs = [
            log("==> tests/test_a.py", "Ran 1 test in 10.000s", "==> tests/test_short.py", "Ran 1 test in 0.200s"),
            log("==> tests/test_a.py", "Ran 1 test in 90.000s", "==> scripts/test_b.py", "Ran 1 test in 6.400s"),
            log("==> tests/test_a.py", "Ran 1 test in 20.000s"),
        ]
        text = shards.record(logs)
        self.assertEqual(text, shards.DURATIONS_HEADER + "6\tscripts/test_b.py\n20\ttests/test_a.py\n")

    def test_an_entry_no_log_has_a_block_for_is_kept(self):
        logs = [log("==> tests/test_a.py", "Ran 1 test in 20.000s")]
        text = shards.record(logs, {"tests/test_a.py": 90.0, "tests/test_other_shard.py": 300.0})
        self.assertEqual(text, shards.DURATIONS_HEADER + "20\ttests/test_a.py\n300\ttests/test_other_shard.py\n")

    def test_what_record_writes_is_what_read_durations_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "durations.tsv")
            path.write_text(shards.record([log("==> tests/test_a.py", "Ran 1 test in 20.000s")]))
            self.assertEqual(shards.read_durations(path), {"tests/test_a.py": 20.0})

    def test_a_missing_durations_file_is_an_empty_record(self):
        self.assertEqual(shards.read_durations(Path("/nonexistent/durations.tsv")), {})


class ShardWallSecondsTest(unittest.TestCase):
    """A shard's predicted time is its wall time on its workers, as xargs hands the files out."""

    def wall(self, seconds: list[int], workers: int) -> float:
        names = [f"tests/test_{index}.py" for index in range(len(seconds))]
        durations = {name: value - shards.PER_FILE_OVERHEAD_SECONDS for name, value in zip(names, seconds)}
        (wall,) = shards.shard_wall_seconds([names], durations, workers)
        return wall

    def test_one_worker_takes_the_sum(self):
        self.assertEqual(self.wall([100, 50, 50, 50], 1), 250)

    def test_each_file_goes_to_the_worker_that_is_free_first(self):
        # 100 to the first worker; the three 50s to the second, the first, the second.
        self.assertEqual(self.wall([100, 50, 50, 50], 2), 150)
        self.assertEqual(self.wall([100, 50, 50, 50], 4), 100)

    def test_a_shard_takes_at_least_its_longest_file(self):
        self.assertEqual(self.wall([300] + [10] * 10, 4), 300)
        self.assertEqual(self.wall([300] + [10] * 10, 64), 300)

    def test_with_no_long_file_a_shard_takes_about_its_sum_over_the_workers(self):
        self.assertEqual(self.wall([10] * 40, 4), 100)

    def test_the_files_run_in_the_order_the_shard_gives_them(self):
        self.assertEqual(self.wall([300, 10, 10], 2), 300)
        self.assertEqual(self.wall([10, 10, 300], 2), 310)

    def test_a_shard_with_no_file_takes_no_time(self):
        self.assertEqual(shards.shard_wall_seconds([[]], {}, 4), [0])

    def test_each_shard_is_predicted_on_its_own_workers(self):
        names = ["tests/test_a.py", "tests/test_b.py"]
        durations = {"tests/test_a.py": 99, "tests/test_b.py": 49}
        self.assertEqual(shards.shard_wall_seconds([[names[0]], [names[1]]], durations, 4), [100, 50])


class CompareTest(unittest.TestCase):
    """`compare` predicts both splits by the re-recorded durations.

    Most cases give a shard one worker, where its wall time is the sum of its
    files, so the arithmetic of the split shows in the numbers.
    """

    FILES = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py", "tests/test_d.py"]
    CHECKED_IN = {"tests/test_a.py": 100, "tests/test_b.py": 90}

    def test_a_split_that_differs_only_under_the_longest_file_is_not_a_refresh(self):
        """One 360 s file and thirty of 40 s, two shards of four workers. The checked-in file
        knows the long file alone, so its split puts the thirty together: by the sum of seconds
        that shard is far behind the re-recorded split's, and by wall time neither split ends
        before the long file does."""
        long_file = "tests/test_long.py"
        others = [f"tests/test_{index:02}.py" for index in range(30)]
        files = [long_file, *others]
        checked_in = {long_file: 359}
        refreshed = {long_file: 359, **{name: 40 for name in others}}
        summed_now, summed_then, by_sum = shards.compare(files, checked_in, refreshed, 2, 1)
        self.assertEqual((max(summed_now), max(summed_then)), (30 * 41, 360 + 11 * 41))
        self.assertTrue(by_sum)
        now, then, warranted = shards.compare(files, checked_in, refreshed, 2, 4)
        self.assertEqual((max(now), max(then)), (360, 360))
        self.assertFalse(warranted)

    def test_a_split_that_puts_a_shard_past_the_longest_file_is_a_refresh(self):
        # Sixty of 40 s beside the long file: the checked-in split's second shard takes 615 s
        # on four workers, and the re-recorded split's two shards about 380 s each.
        long_file = "tests/test_long.py"
        others = [f"tests/test_{index:02}.py" for index in range(60)]
        refreshed = {long_file: 359, **{name: 40 for name in others}}
        now, then, warranted = shards.compare([long_file, *others], {long_file: 359}, refreshed, 2, 4)
        self.assertEqual(max(now), 15 * 41)
        self.assertLess(max(then), 400)
        self.assertTrue(warranted)

    def test_the_same_durations_change_nothing(self):
        now, then, warranted = shards.compare(self.FILES, self.CHECKED_IN, dict(self.CHECKED_IN), 2, 1)
        self.assertEqual(now, then)
        self.assertFalse(warranted)

    def test_each_split_is_weighed_by_the_re_recorded_durations(self):
        refreshed = {**self.CHECKED_IN, "tests/test_c.py": 100, "tests/test_d.py": 90}
        now, then, warranted = shards.compare(self.FILES, self.CHECKED_IN, refreshed, 2, 1)
        # Checked in: a alone, b with c and d. Re-recorded: a with b, c with d.
        self.assertEqual(now, [101, 91 + 101 + 91])
        self.assertEqual(then, [101 + 91, 101 + 91])
        self.assertTrue(warranted)

    def test_durations_that_all_shrink_alike_are_not_a_refresh(self):
        # Every file a third faster: the totals move, the split does not.
        checked_in = {name: 90 for name in self.FILES}
        refreshed = {name: 60 for name in self.FILES}
        now, then, warranted = shards.compare(self.FILES, checked_in, refreshed, 2, 1)
        self.assertEqual(now, then)
        self.assertFalse(warranted)

    def test_a_difference_of_exactly_the_margin_is_not_past_it(self):
        # Checked in, a and b are long and c and d have no entry: a with c, b with d.
        # Re-recorded, with the overhead, a is 50 + extra, b and c are 50 and d is
        # 50 - extra: the checked-in split holds 100 + extra against 100 - extra, and
        # the re-recorded one, a with d and b with c, holds 100 against 100.
        margin = shards.REFRESH_MARGIN_PERCENT
        overhead = shards.PER_FILE_OVERHEAD_SECONDS
        checked_in = {"tests/test_a.py": 100, "tests/test_b.py": 100}
        for extra, expected in ((margin, False), (margin + 1, True)):
            refreshed = {
                "tests/test_a.py": 50 + extra - overhead,
                "tests/test_b.py": 50 - overhead,
                "tests/test_c.py": 50 - overhead,
                "tests/test_d.py": 50 - extra - overhead,
            }
            with self.subTest(extra=extra):
                now, then, warranted = shards.compare(self.FILES, checked_in, refreshed, 2, 1)
                self.assertEqual((max(now), max(then)), (100 + extra, 100))
                self.assertEqual(warranted, expected)

    def test_the_report_ends_with_the_answer(self):
        for warranted, word in ((True, "refresh=true"), (False, "refresh=false")):
            lines = shards.compare_report([10.0, 30.4], [20.0, 20.4], warranted, 4).splitlines()
            self.assertEqual(lines[0], "shard 1/2: 10 s wall on 4 workers with the checked-in durations, 20 s re-recorded")
            self.assertIn("slowest shard: 30 s wall on 4 workers with the checked-in durations, 20 s re-recorded", lines[2])
            self.assertEqual(lines[-1], word)

    def test_every_line_of_the_report_but_the_answer_names_the_unit(self):
        for workers, unit in ((4, "s wall on 4 workers"), (1, "s wall on 1 worker ")):
            lines = shards.compare_report([10.0, 30.0], [20.0, 20.0], False, workers).splitlines()
            for line in lines[:-1]:
                with self.subTest(workers=workers, line=line):
                    self.assertIn(unit, line)


class WriteDurationsTest(unittest.TestCase):
    """The durations file changes whole or not at all."""

    BEFORE = shards.DURATIONS_HEADER + "40\ttests/test_gone_long_ago.py\n"
    LOG = log("==> tests/test_a.py", "Ran 1 test in 20.000s")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name, "durations.tsv")
        self.path.write_text(self.BEFORE)

    def left_behind(self) -> list[str]:
        return sorted(entry.name for entry in Path(self.tmp.name).iterdir())

    def test_it_writes_the_file_and_leaves_nothing_beside_it(self):
        shards.write_durations(self.path, [self.LOG])
        self.assertEqual(shards.read_durations(self.path), {"tests/test_a.py": 20.0})
        self.assertEqual(self.left_behind(), ["durations.tsv"])

    def test_a_write_that_fails_part_way_leaves_the_file_as_it_was(self):
        real_fdopen = os.fdopen

        def half_written(handle, *args, **kwargs):
            # As a full disk does: some of the text is on disk when the write raises.
            with real_fdopen(handle, *args, **kwargs) as partial:
                partial.write("0\ttests/test_half")
            raise OSError("no space left on device")

        with mock.patch.object(shards.os, "fdopen", half_written), self.assertRaises(OSError):
            shards.write_durations(self.path, [self.LOG])
        self.assertEqual(self.path.read_text(), self.BEFORE)
        self.assertEqual(self.left_behind(), ["durations.tsv"])

    def test_a_failure_after_the_text_is_written_leaves_no_file_behind(self):
        for step in ("chmod", "replace"):
            with self.subTest(step=step):
                with mock.patch.object(shards.os, step, side_effect=OSError("refused")), self.assertRaises(OSError):
                    shards.write_durations(self.path, [self.LOG])
                self.assertEqual(self.path.read_text(), self.BEFORE)
                self.assertEqual(self.left_behind(), ["durations.tsv"])

    def test_a_stop_from_the_keyboard_leaves_no_file_behind(self):
        with mock.patch.object(shards.os, "replace", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            shards.write_durations(self.path, [self.LOG])
        self.assertEqual(self.left_behind(), ["durations.tsv"])

    def test_a_link_to_the_file_stays_a_link_and_the_file_it_names_is_replaced(self):
        elsewhere = Path(self.tmp.name, "elsewhere")
        elsewhere.mkdir()
        real = elsewhere / "real.tsv"
        real.write_text(self.BEFORE)
        self.path.unlink()
        self.path.symlink_to(real)
        shards.write_durations(self.path, [self.LOG])
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(Path(os.readlink(self.path)), real)
        self.assertFalse(real.is_symlink())
        self.assertEqual(shards.read_durations(real), {"tests/test_a.py": 20.0})
        self.assertEqual(sorted(entry.name for entry in elsewhere.iterdir()), ["real.tsv"])
        self.assertEqual(self.left_behind(), ["durations.tsv", "elsewhere"])

    def test_the_file_keeps_its_mode(self):
        for mode in (0o644, 0o600, 0o664):
            with self.subTest(mode=oct(mode)):
                self.path.chmod(mode)
                shards.write_durations(self.path, [self.LOG])
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), mode)

    def test_a_file_that_was_not_there_gets_the_mode_of_a_new_file(self):
        self.path.unlink()
        shards.write_durations(self.path, [self.LOG])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), shards.NEW_FILE_MODE)

    def test_a_file_of_the_partial_name_is_neither_written_nor_removed(self):
        """The name the write once used: a file there is someone else's, and a link there
        would have had the new text written through it."""
        victim = Path(self.tmp.name, "victim")
        victim.write_text("mine\n")
        beside = self.path.with_name(self.path.name + shards.PARTIAL_SUFFIX)
        for plant in (lambda: beside.write_text("mine\n"), lambda: beside.symlink_to(victim)):
            plant()
            shards.write_durations(self.path, [self.LOG])
            self.assertEqual(beside.read_text(), "mine\n")
            self.assertEqual(victim.read_text(), "mine\n")
            self.assertEqual(shards.read_durations(self.path), {"tests/test_a.py": 20.0})
            self.assertEqual(self.left_behind(), ["durations.tsv", beside.name, "victim"])
            with mock.patch.object(shards.os, "replace", side_effect=OSError("refused")), self.assertRaises(OSError):
                shards.write_durations(self.path, [self.LOG])
            self.assertEqual(self.left_behind(), ["durations.tsv", beside.name, "victim"])
            beside.unlink()

    def test_a_rename_that_fails_leaves_the_file_as_it_was(self):
        with mock.patch.object(shards.os, "replace", side_effect=OSError("cross-device link")), self.assertRaises(OSError):
            shards.write_durations(self.path, [self.LOG])
        self.assertEqual(self.path.read_text(), self.BEFORE)
        self.assertEqual(self.left_behind(), ["durations.tsv"])

    def test_the_new_text_goes_to_another_file_and_is_renamed_over_this_one(self):
        with mock.patch.object(shards.os, "replace", wraps=shards.os.replace) as replace:
            shards.write_durations(self.path, [self.LOG])
        ((source, target), _) = replace.call_args
        self.assertEqual(Path(target), self.path.resolve())
        self.assertNotEqual(Path(source), self.path.resolve())
        self.assertEqual(Path(source).parent, self.path.resolve().parent)


class CommandLineTest(unittest.TestCase):
    def run_script(self, *args: str, stdin: str = "") -> subprocess.CompletedProcess:
        # Not from the repository root: `record` finds the sweep's files from the script's own place.
        with tempfile.TemporaryDirectory() as cwd:
            return subprocess.run(
                [sys.executable, str(SCRIPT), *args], input=stdin, capture_output=True, text=True, cwd=cwd
            )

    def test_assign_prints_the_shard_one_file_to_a_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            durations = Path(tmp, "durations.tsv")
            durations.write_text("# comment\n30\ttests/test_b.py\n")
            done = self.run_script("assign", str(durations), "1/1", stdin="tests/test_a.py\ntests/test_b.py\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "tests/test_b.py\ntests/test_a.py\n")

    def test_assign_prints_the_bad_word_for_a_malformed_shard(self):
        done = self.run_script("assign", str(DURATIONS_FILE), "2/1", stdin="tests/test_a.py\n")
        self.assertEqual(done.stdout.split(), [shards.BAD_SHARD_WORD])

    def test_record_writes_the_durations_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            shard_log, durations = Path(tmp, "shard.log"), Path(tmp, "durations.tsv")
            shard_log.write_text(log("==> tests/test_a.py", "Ran 1 test in 20.000s"))
            done = self.run_script("record", str(durations), str(shard_log))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(shards.read_durations(durations), {"tests/test_a.py": 20.0})

    def test_record_keeps_the_entry_of_a_file_that_exists_and_drops_one_that_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            shard_log, durations = Path(tmp, "shard.log"), Path(tmp, "durations.tsv")
            shard_log.write_text(log("==> tests/test_a.py", "Ran 1 test in 20.000s"))
            kept = Path(__file__).resolve().relative_to(_REPO_ROOT).as_posix()
            durations.write_text(f"300\t{kept}\n40\ttests/test_deleted_long_ago.py\n")
            done = self.run_script("record", str(durations), str(shard_log))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(shards.read_durations(durations), {"tests/test_a.py": 20.0, kept: 300.0})

    def test_compare_prints_the_shards_and_the_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            checked_in, refreshed = Path(tmp, "checked-in.tsv"), Path(tmp, "refreshed.tsv")
            checked_in.write_text("100\ttests/test_a.py\n90\ttests/test_b.py\n")
            refreshed.write_text(checked_in.read_text() + "100\ttests/test_c.py\n90\ttests/test_d.py\n")
            files = "tests/test_a.py\ntests/test_b.py\ntests/test_c.py\ntests/test_d.py\n"
            done = self.run_script("compare", str(checked_in), str(refreshed), "2", "1", stdin=files)
            same = self.run_script("compare", str(refreshed), str(refreshed), "2", "1", stdin=files)
            wide = self.run_script("compare", str(checked_in), str(refreshed), "2", "4", stdin=files)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines()[-1], "refresh=true")
        self.assertIn("283 s wall on 1 worker with the checked-in durations, 192 s re-recorded", done.stdout)
        # On four workers each file has a worker of its own: both splits take the longest file.
        self.assertIn("101 s wall on 4 workers with the checked-in durations, 101 s re-recorded", wide.stdout)
        self.assertEqual(wide.stdout.splitlines()[-1], "refresh=false")
        self.assertEqual(same.returncode, 0, same.stderr)
        self.assertEqual(same.stdout.splitlines()[-1], "refresh=false")

    def test_compare_refuses_a_durations_file_that_is_not_there(self):
        with tempfile.TemporaryDirectory() as tmp:
            present, absent = Path(tmp, "present.tsv"), Path(tmp, "absent.tsv")
            present.write_text("100\ttests/test_a.py\n")
            for first, second in ((present, absent), (absent, present)):
                with self.subTest(missing=(first == absent and "first") or "second"):
                    done = self.run_script("compare", str(first), str(second), "2", "4", stdin="tests/test_a.py\n")
                    self.assertEqual(done.returncode, shards.EXIT_USAGE)
                    self.assertIn(str(absent), done.stderr)
                    self.assertNotIn("refresh=", done.stdout)

    def test_compare_takes_the_most_workers_it_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            durations = Path(tmp, "durations.tsv")
            durations.write_text("100\ttests/test_a.py\n")
            most = str(shards.MAX_WORKERS)
            done = self.run_script("compare", str(durations), str(durations), "2", most, stdin="tests/test_a.py\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"s wall on {most} workers", done.stdout)

    def test_compare_refuses_a_durations_file_with_no_entry(self):
        """Zero bytes, or the header alone: every test file would weigh the same, and the
        answer would be `refresh=false` about nothing."""
        with tempfile.TemporaryDirectory() as tmp:
            present, hollow = Path(tmp, "present.tsv"), Path(tmp, "hollow.tsv")
            present.write_text("100\ttests/test_a.py\n")
            for text in ("", shards.DURATIONS_HEADER, "\n\n"):
                hollow.write_text(text)
                for first, second in ((present, hollow), (hollow, present), (hollow, hollow)):
                    with self.subTest(text=text, first=first.name, second=second.name):
                        done = self.run_script("compare", str(first), str(second), "2", "4", stdin="tests/test_a.py\n")
                        self.assertEqual(done.returncode, shards.EXIT_USAGE)
                        self.assertIn(f"no entry in the durations file at {hollow}", done.stderr)
                        self.assertEqual(done.stdout, "")

    def test_compare_refuses_an_empty_list_of_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            durations = Path(tmp, "durations.tsv")
            durations.write_text("100\ttests/test_a.py\n")
            for stdin in ("", "\n"):
                with self.subTest(stdin=stdin):
                    done = self.run_script("compare", str(durations), str(durations), "2", "4", stdin=stdin)
                    self.assertEqual(done.returncode, shards.EXIT_USAGE)
                    self.assertIn("no test file", done.stderr)
                    self.assertNotIn("refresh=", done.stdout)

    def verify(self, text: bytes) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            durations = Path(tmp, "durations.tsv")
            durations.write_bytes(text)
            return self.run_script("verify", str(durations))

    def test_verify_takes_a_file_record_writes(self):
        header = shards.DURATIONS_HEADER
        for text in (
            header,
            header + f"{shards.MIN_RECORDED_SECONDS}\ttests/test_a.py\n",
            # A path the checkout does not have: the logs of the last runs can name a file main has since lost.
            header + "100\tscripts/test_b.py\n90\ttests/no_such_test_file.py\n",
            shards.record(["==> tests/test_a.py\nRan 3 tests in 41.6s\n"]),
        ):
            with self.subTest(text=text):
                done = self.verify(text.encode())
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(done.stdout, "")

    def test_verify_refuses_a_file_record_does_not_write(self):
        header = shards.DURATIONS_HEADER
        for text in (
            "",
            "100\ttests/test_a.py\n",
            header.splitlines(True)[0] + "100\ttests/test_a.py\n",
            header + "90\ttests/test_b.py\n100\ttests/test_a.py\n",
            header + "100\ttests/test_a.py\n90\ttests/test_a.py\n",
            header + "100\ttests/test_a.py\n100\ttests/test_a.py\n",
            header + f"{shards.MIN_RECORDED_SECONDS - 1}\ttests/test_a.py\n",
            header + "0\ttests/test_a.py\n",
            header + "007\ttests/test_a.py\n",
            header + "12.0\ttests/test_a.py\n",
            header + "1e2\ttests/test_a.py\n",
            header + "twelve\ttests/test_a.py\n",
            header + "inf\ttests/test_a.py\n",
            header + "nan\ttests/test_a.py\n",
            header + "9" * 400 + "\ttests/test_a.py\n",
            header + "12 tests/test_a.py\n",
            header + "12\ttests/test_a.py",
            header + "12\ttests/test_a.py\r\n",
            header + "12\ttests/test_a.py\n\n",
            header + "# a comment below the header\n12\ttests/test_a.py\n",
            header + "12\ttests/test_a.py\n" + header,
        ):
            with self.subTest(text=text):
                done = self.verify(text.encode())
                self.assertEqual(done.returncode, shards.EXIT_NOT_RECORDED)
                self.assertIn("is not a file `record` writes", done.stderr)

    def test_verify_refuses_a_file_it_cannot_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            done = self.run_script("verify", str(Path(tmp, "absent.tsv")))
        self.assertEqual(done.returncode, shards.EXIT_NOT_RECORDED)
        self.assertIn("cannot read", done.stderr)
        done = self.verify(b"\xff\n")
        self.assertEqual(done.returncode, shards.EXIT_NOT_RECORDED)
        self.assertIn("cannot read", done.stderr)

    def test_verify_writes_nothing(self):
        for text in (shards.DURATIONS_HEADER + "100\ttests/test_a.py\n", "90\ttests/test_b.py\n100\ttests/test_a.py\n"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                durations = Path(tmp, "durations.tsv")
                durations.write_text(text)
                before = durations.stat()
                self.run_script("verify", str(durations))
                self.assertEqual(durations.read_text(), text)
                self.assertEqual(durations.stat().st_mtime_ns, before.st_mtime_ns)
                self.assertEqual(durations.stat().st_ino, before.st_ino)
                self.assertEqual([entry.name for entry in Path(tmp).iterdir()], [durations.name])

    def test_verify_takes_the_checked_in_file(self):
        done = self.run_script("verify", str(DURATIONS_FILE))
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_anything_else_is_a_usage_error(self):
        for args in (
            (),
            ("assign",),
            ("assign", "x"),
            ("record", "x"),
            ("split", "a", "b"),
            ("compare", "a", "b"),
            ("compare", "a", "b", "2"),
            ("compare", "a", "b", "0", "4"),
            ("compare", "a", "b", "2/5", "4"),
            ("compare", "a", "b", "2", "0"),
            ("compare", "a", "b", "2", "four"),
            ("compare", "a", "b", "2", str(shards.MAX_WORKERS + 1)),
            ("compare", "a", "b", "2", "9" * 30),
            ("compare", "a", "b", "2", "4", "extra"),
            ("verify",),
            ("verify", "a", "b"),
        ):
            with self.subTest(args=args):
                done = self.run_script(*args)
                self.assertEqual(done.returncode, shards.EXIT_USAGE)
                self.assertIn("usage:", done.stderr)


class CheckedInDurationsTest(unittest.TestCase):
    def test_the_file_is_one_record_would_write(self):
        text = DURATIONS_FILE.read_text()
        self.assertTrue(text.startswith(shards.DURATIONS_HEADER))
        durations = shards.read_durations(DURATIONS_FILE)
        self.assertTrue(durations)
        names = [line.split(shards.FIELD_SEPARATOR)[1] for line in text[len(shards.DURATIONS_HEADER) :].splitlines()]
        self.assertEqual(names, sorted(names))
        self.assertEqual(len(names), len(set(names)), "a file has two durations")
        self.assertGreaterEqual(min(durations.values()), shards.MIN_RECORDED_SECONDS)


if __name__ == "__main__":
    unittest.main()

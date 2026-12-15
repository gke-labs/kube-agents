"""Unit tests for feedback_prompt_row.py, the feedback request as a helpers script row (#9839).

Run: python3 -m unittest agents/platform/scripts/test_feedback_prompt_row.py

What matters: at most one request per install, counting the Hermes job it
replaces. A run publishes its claim before it prints, and the row stays silent
for an install Hermes already asked. The store is a fake with the broker's
semantics (write-once run records, writer stamps), read through the real
report_status.current_run_record.
"""

import io
import os
import sys
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPORT_SCRIPTS = HERE.parent / "skills" / "fleet-audit" / "scripts"
sys.path.insert(0, str(HERE))

import feedback_prompt as fp  # noqa: E402
import feedback_prompt_row as row  # noqa: E402

row.WORKER_REPORT_SCRIPTS = str(REPORT_SCRIPTS)
rs = row._report_status()

STREAM = "feedback-prompt"
REPO = "no-forge"
DAY = 86400
# An install at 09:30 UTC; the row and Hermes tick at 13:00 UTC.
INSTALLED = datetime(2026, 11, 2, 9, 30, tzinfo=timezone.utc)


def tick(day: int, at: datetime = INSTALLED) -> datetime:
    """The 13:00 UTC tick `day` days after the install's date."""
    return (at + timedelta(days=day)).replace(hour=13, minute=0, second=0, microsecond=0)


class FakeStore:
    """The broker's store for one stream: write-once run records, stamped writers."""

    def __init__(self):
        self.records, self.ring = {}, {}
        self.latest, self.latest_by = None, None
        self.run = None
        self.fail_on = None
        self.reads_fail = False
        self.writes = 0

    def _check(self, what):
        if self.fail_on == what:
            raise rs.ReportStoreUnavailable(f"{what} failed")
        self.writes += 1

    def latest_writer(self, audit_id, repo):
        if self.reads_fail:
            raise rs.ReportStoreUnavailable("no answer")
        return self.latest_by

    def list_runs(self, audit_id, repo):
        return sorted(self.ring)

    def run_writer(self, audit_id, repo, name):
        return self.ring[name][1] if name in self.ring else None

    def read_run_record(self, prefix, audit_id, repo, run_id):
        return self.records.get(prefix + run_id)

    def write_run_record(self, prefix, audit_id, repo, run_id, data):
        self._check("state")
        key = prefix + run_id
        if key in self.records and self.records[key] != data:
            raise rs.ReportStoreError("409: written once")
        self.records[key] = data

    def write_run(self, audit_id, repo, name, data):
        self._check("ring")
        self.ring[name] = (data, f"{rs.REPORT_WRITER_BUILTIN}:{audit_id}:{self.run}")

    def write_latest(self, audit_id, repo, data):
        self._check("latest")
        self.latest, self.latest_by = data, f"{rs.REPORT_WRITER_BUILTIN}:{audit_id}:{self.run}"


class Case(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore()
        self.runs = 0
        self.env = unittest.mock.patch.dict(os.environ, {"KA_PARAM_INSTALLED_AT": "2026-11-02T09:30:00Z"})
        self.env.start()
        for name in ("KA_PARAM_ENABLED", "KA_PARAM_DELAY", "KA_PARAM_DRY_RUN"):
            os.environ.pop(name, None)

    def tearDown(self):
        self.env.stop()

    def run_at(self, when: datetime, out=None) -> tuple[int, str]:
        self.runs += 1
        run_id = f"task-{self.runs:04d}"
        self.store.run = run_id
        out = out if out is not None else io.StringIO()
        code = row.main(lambda: row.Store(self.store, STREAM, REPO, run_id, (rs.ReportStoreError,)),
                        clock=lambda: when, out=out)
        return code, out.getvalue() if isinstance(out, io.StringIO) else ""

    def assertSilent(self, result):
        self.assertEqual(result, (0, row.SILENT + "\n"))

    def assertPosted(self, result):
        self.assertEqual(result, (0, fp.MESSAGE))


class NewInstall(Case):
    def test_asks_once_on_the_due_tick(self):
        self.assertSilent(self.run_at(tick(0)))  # records first_seen
        writes = self.store.writes
        for day in range(1, 7):
            self.assertSilent(self.run_at(tick(day)))
        self.assertEqual(self.store.writes, writes, "a quiet run before the due tick writes nothing")
        self.assertPosted(self.run_at(tick(7)))
        for day in range(8, 30):
            self.assertSilent(self.run_at(tick(day)))

    def test_a_late_row_still_asks_once_it_saw_the_install_before_due(self):
        self.assertSilent(self.run_at(tick(0)))
        # The row missed days 7 to 9 (the store was down, say).
        self.assertPosted(self.run_at(tick(10)))
        self.assertSilent(self.run_at(tick(11)))

    def test_delay_parameter(self):
        os.environ["KA_PARAM_DELAY"] = "2d"
        self.assertSilent(self.run_at(tick(0)))
        self.assertSilent(self.run_at(tick(1)))
        self.assertPosted(self.run_at(tick(2)))


class GoLiveOnAnOlderInstall(Case):
    def test_past_due_by_a_day_is_hermess(self):
        self.assertSilent(self.run_at(tick(40)))
        self.assertIn(b'"how":"before-row"', self.store.records["state-task-0001"])
        for day in range(41, 60):
            self.assertSilent(self.run_at(tick(day)))

    def test_first_run_on_the_due_tick_asks(self):
        # Installed at 09:30 on day 0: due day 7 09:30, and the row's first
        # tick is day 7 13:00. Hermes's first tick was day 0 13:00, so it was
        # due day 7 13:00 too, the tick it never reached.
        self.assertPosted(self.run_at(tick(7)))
        self.assertSilent(self.run_at(tick(8)))

    def test_boundary(self):
        due = INSTALLED + timedelta(days=7)
        self.assertSilent(self.run_at(due + timedelta(seconds=row.HERMES_TICK_SECONDS)))
        self.store = FakeStore()
        self.assertPosted(self.run_at(due + timedelta(seconds=row.HERMES_TICK_SECONDS - 1)))

    def test_hermes_and_the_row_ask_exactly_once_between_them(self):
        """For installs across a day and upgrades across a fortnight: Hermes or the row asks, never both.

        Never neither, but for an install whose first Hermes tick came a day or
        more after it: there the row's first run on its due day reads as
        Hermes's and stays silent (HERMES_TICK_SECONDS).
        """
        for install_minute in range(0, 24 * 60, 17):
            installed = datetime(2026, 11, 2, tzinfo=timezone.utc) + timedelta(minutes=install_minute)
            # Hermes's first tick: the first 13:00 after the install; it asks a week later.
            first = installed.replace(hour=13, minute=0, second=0, microsecond=0)
            if first <= installed:
                first += timedelta(days=1)
            hermes_asks = first + timedelta(days=7)
            for upgrade_hour in range(0, 15 * 24, 5):
                upgraded = installed + timedelta(hours=upgrade_hour)
                row_first = upgraded.replace(hour=13, minute=0, second=0, microsecond=0)
                if row_first < upgraded:
                    row_first += timedelta(days=1)
                hermes_asked = hermes_asks < upgraded
                self.store = FakeStore()
                with unittest.mock.patch.dict(os.environ, {"KA_PARAM_INSTALLED_AT": installed.isoformat()}):
                    posted = 0
                    for day in range(0, 20):
                        code, text = self.run_at(row_first + timedelta(days=day))
                        self.assertEqual(code, 0)
                        posted += text == fp.MESSAGE
                late_first_tick = first - installed >= timedelta(hours=24, minutes=-5)  # not the script's constant
                with self.subTest(installed=installed.isoformat(), upgraded=upgraded.isoformat()):
                    self.assertLessEqual(int(hermes_asked) + posted, 1)
                    if not late_first_tick:
                        self.assertEqual(int(hermes_asked) + posted, 1)


class ClaimBeforePost(Case):
    def test_a_crash_after_latest_posts_nothing_ever(self):
        self.assertSilent(self.run_at(tick(0)))

        class Dies(io.StringIO):
            def write(self, text):
                raise BrokenPipeError("killed after latest")

        with self.assertRaises(BrokenPipeError):
            self.run_at(tick(7), out=Dies())
        for day in range(8, 20):
            self.assertSilent(self.run_at(tick(day)))

    def test_a_failed_latest_leaves_the_request_to_the_next_run(self):
        # The claim isn't published until latest names it; nothing was printed.
        self.assertSilent(self.run_at(tick(0)))
        self.store.fail_on = "latest"
        self.assertEqual(self.run_at(tick(7)), (1, ""))
        self.store.fail_on = None
        self.assertPosted(self.run_at(tick(8)))
        for day in range(9, 20):
            self.assertSilent(self.run_at(tick(day)))

    def test_a_failed_ring_entry_leaves_the_request_to_the_next_run(self):
        self.assertSilent(self.run_at(tick(0)))
        self.store.fail_on = "ring"
        self.assertEqual(self.run_at(tick(7)), (1, ""))
        self.store.fail_on = None
        self.assertPosted(self.run_at(tick(8)))
        self.assertSilent(self.run_at(tick(9)))

    def test_an_unreadable_store_prints_nothing(self):
        self.store.reads_fail = True
        self.assertEqual(self.run_at(tick(7)), (1, ""))


class Inputs(Case):
    def test_off_does_nothing(self):
        os.environ["KA_PARAM_ENABLED"] = "false"
        self.assertSilent(self.run_at(tick(7)))
        self.assertEqual(self.store.writes, 0)

    def test_off_then_on_after_the_due_date_never_asks(self):
        os.environ["KA_PARAM_ENABLED"] = "false"
        self.assertSilent(self.run_at(tick(7)))
        os.environ["KA_PARAM_ENABLED"] = "true"
        for day in range(9, 30):
            self.assertSilent(self.run_at(tick(day)))

    def test_dry_run_writes_nothing_and_prints_silent_when_due(self):
        os.environ["KA_PARAM_DRY_RUN"] = "true"
        for day in range(0, 20):
            self.assertSilent(self.run_at(tick(day)))
        self.assertEqual(self.store.writes, 0)

    def test_bad_inputs_fail_and_print_nothing(self):
        for name, value in (("KA_PARAM_DELAY", "a week"), ("KA_PARAM_INSTALLED_AT", ""),
                            ("KA_PARAM_INSTALLED_AT", "yesterday"), ("KA_PARAM_INSTALLED_AT", "2026-11-02T09:30:00")):
            with self.subTest(name=name, value=value), unittest.mock.patch.dict(os.environ, {name: value}):
                self.assertEqual(self.run_at(tick(7)), (1, ""))
        self.assertEqual(self.store.writes, 0)

    def test_a_record_from_another_version_fails(self):
        self.store.records["state-seed"] = b'{"v":2}\n'
        self.assertEqual(self.run_at(tick(7)), (1, ""))


if __name__ == "__main__":
    unittest.main()

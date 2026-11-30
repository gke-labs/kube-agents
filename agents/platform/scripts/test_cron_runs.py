"""cron_runs reads back what a scheduled job's runs printed (#7228).

The documents below are the scheduler's own, copied from a running install: a no_agent job that
printed, one that printed nothing, and an agent job whose document carries its whole prompt.

Run: cd agents/platform/scripts && python3 -m unittest test_cron_runs
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.absolute()))

import cron_runs  # noqa: E402

PRINTED_NO_AGENT = """# Cron Job: Topology Skew & Leeway Watch

**Job ID:** leeway-watch
**Run Time:** 2026-11-30 08:30:46
**Mode:** no_agent (script)

---

**1 pod placement problem on cluster platform-agent-host (still open)**
- gmp-operator (gmp-system) on platform-agent-host: 100% of its pods in one zone; no clear cause found
Ask me how to fix any of these. If they're still open, I'll post them again on or after 2026-12-07.
"""

SILENT_NO_AGENT = """# Cron Job: Controller Stall Watch

**Job ID:** stall-watch
**Run Time:** 2026-11-30 18:30:16
**Mode:** no_agent (script)
**Status:** silent (empty output)
"""

AGENT_JOB = """# Cron Job: Security & RBAC Posture Audit

**Job ID:** compliance-audit
**Run Time:** 2026-11-30 06:22:04
**Schedule:** N/A

## Prompt

[IMPORTANT: The user has invoked the "fleet-audit" skill.]

---
name: fleet-audit
description: Publish the findings of an autonomous fleet audit.
---

# fleet-audit
A skill body with its own --- separators and a ## Response example.

## Response

Filed the RBAC posture ledger: 2 findings, 1 new.
"""

SILENT_AGENT_JOB = AGENT_JOB.rsplit("## Response", 1)[0] + "## Response\n\n[SILENT]\n"

ROSTER = {
    "jobs": [
        {
            "id": "leeway-watch",
            "name": "Topology Skew & Leeway Watch",
            "schedule": {"kind": "cron", "expr": "30 8 * * *", "display": "30 8 * * *"},
            "deliver": "chat",
            "no_agent": True,
            "enabled": True,
            "last_run_at": "2026-11-30T08:30:49.622952+00:00",
            "last_status": "ok",
            "last_error": None,
            "last_delivery_error": None,
            "prompt": "not returned",
        }
    ]
}

AGENT_LOG = """2026-11-30 08:30:13,706 INFO cron.scheduler: Job 'chat-delivery-watch' (no_agent): empty stdout — silent run
2026-11-30 08:31:01,778 INFO cron.scheduler: Output saved to: /opt/data/profiles/platform/cron/output/leeway-watch/2026-11-30_08-30-46.md
2026-11-30 08:31:04,068 INFO hermes_plugins.chat_platform.adapter: chat relay: report handed to the relay (job_id=leeway-watch)
2026-11-30 08:31:04,071 INFO cron.scheduler: Job 'leeway-watch': delivered to chat:cron-reports
2026-11-29 08:31:04,071 INFO cron.scheduler: Job 'leeway-watch': delivered to chat:cron-reports
"""


class CronRunsTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.cron = self.home / "cron"
        self.cron.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def write_run(self, job_id: str, stamp: str, document: str) -> Path:
        folder = self.cron / "output" / job_id
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{stamp}.md"
        path.write_text(document, encoding="utf-8")
        return path

    def write_roster(self, roster=ROSTER):
        (self.cron / "jobs.json").write_text(json.dumps(roster), encoding="utf-8")

    def write_log(self, text=AGENT_LOG, name="agent.log"):
        logs = self.home / "logs"
        logs.mkdir(exist_ok=True)
        (logs / name).write_text(text, encoding="utf-8")


class DocumentTests(unittest.TestCase):
    def test_a_no_agent_document_returns_what_the_script_printed(self):
        self.assertEqual(
            cron_runs.response_text(PRINTED_NO_AGENT),
            "**1 pod placement problem on cluster platform-agent-host (still open)**\n"
            "- gmp-operator (gmp-system) on platform-agent-host: 100% of its pods in one zone; no clear cause found\n"
            "Ask me how to fix any of these. If they're still open, I'll post them again on or after 2026-12-07.",
        )
        self.assertEqual(cron_runs.run_kind(PRINTED_NO_AGENT), cron_runs.KIND_PRINTED)

    def test_an_agent_document_returns_its_last_response_not_its_prompt(self):
        self.assertEqual(cron_runs.response_text(AGENT_JOB), "Filed the RBAC posture ledger: 2 findings, 1 new.")
        self.assertEqual(cron_runs.run_kind(AGENT_JOB), cron_runs.KIND_PRINTED)

    def test_silence_is_the_schedulers_reading_for_both_kinds(self):
        self.assertEqual(cron_runs.run_kind(SILENT_NO_AGENT), cron_runs.KIND_SILENT)
        self.assertEqual(cron_runs.run_kind(SILENT_AGENT_JOB), cron_runs.KIND_SILENT)


class ReadCronRunsTests(CronRunsTestCase):
    def test_the_newest_run_on_a_day_is_returned_with_its_roster_entry_and_delivery(self):
        self.write_roster()
        self.write_log()
        self.write_run("leeway-watch", "2026-11-29_08-30-50", PRINTED_NO_AGENT.replace("still open", "new"))
        self.write_run("leeway-watch", "2026-11-30_08-30-46", PRINTED_NO_AGENT)
        result = cron_runs.read_cron_runs(self.home, "leeway-watch", on="2026-11-30")
        self.assertTrue(result["on_roster"])
        self.assertEqual(result["job"]["schedule"], "30 8 * * *")
        self.assertEqual(result["job"]["last_status"], "ok")
        self.assertNotIn("prompt", result["job"])
        self.assertEqual(result["runs"], ["2026-11-30_08-30-46"])
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["run"]["stamp"], "2026-11-30_08-30-46")
        self.assertEqual(result["run"]["kind"], cron_runs.KIND_PRINTED)
        self.assertIn("still open", result["run"]["text"])
        self.assertFalse(result["run"]["truncated"])
        # The saved line and the delivery line for that run, not the day before's.
        self.assertEqual(len(result["delivery"]), 2)
        self.assertIn("Output saved to:", result["delivery"][0])
        self.assertIn("delivered to chat:cron-reports", result["delivery"][1])
        self.assertTrue(all(line.startswith("2026-11-30") for line in result["delivery"]))

    def test_empty_on_means_the_newest_run(self):
        self.write_run("leeway-watch", "2026-11-29_08-30-50", PRINTED_NO_AGENT)
        self.write_run("leeway-watch", "2026-11-30_08-30-46", SILENT_NO_AGENT)
        result = cron_runs.read_cron_runs(self.home, "leeway-watch")
        self.assertEqual(result["runs"], ["2026-11-30_08-30-46", "2026-11-29_08-30-50"])
        self.assertEqual(result["run"]["kind"], cron_runs.KIND_SILENT)
        self.assertEqual(result["run"]["text"], "")

    def test_a_minute_prefix_picks_one_run(self):
        self.write_run("leeway-watch", "2026-11-30_08-30-46", PRINTED_NO_AGENT)
        self.write_run("leeway-watch", "2026-11-30_09-30-46", SILENT_NO_AGENT)
        self.assertEqual(cron_runs.read_cron_runs(self.home, "leeway-watch", on="2026-11-30_08-30")["run"]["kind"],
                         cron_runs.KIND_PRINTED)

    def test_no_matching_run_names_the_newest_stamps(self):
        for day in ("26", "27", "28", "29"):
            self.write_run("leeway-watch", f"2026-11-{day}_08-30-46", PRINTED_NO_AGENT)
        result = cron_runs.read_cron_runs(self.home, "leeway-watch", on="2026-11-01")
        self.assertIsNone(result["run"])
        self.assertEqual(result["runs"], [])
        self.assertEqual(result["recent"], ["2026-11-29_08-30-46", "2026-11-28_08-30-46", "2026-11-27_08-30-46"])
        self.assertNotIn("delivery", result)

    def test_a_job_off_the_roster_or_with_no_runs_says_so(self):
        self.write_roster()
        result = cron_runs.read_cron_runs(self.home, "no-such-job")
        self.assertFalse(result["on_roster"])
        self.assertIsNone(result["job"])
        self.assertIsNone(result["run"])
        self.assertEqual(result["recent"], [])

    def test_no_log_line_reads_as_unknown(self):
        self.write_run("leeway-watch", "2026-11-30_08-30-46", PRINTED_NO_AGENT)
        self.assertEqual(cron_runs.read_cron_runs(self.home, "leeway-watch")["delivery"], cron_runs.DELIVERY_UNKNOWN)
        self.write_log(AGENT_LOG.replace("2026-11-30 08:3", "2026-11-30 09:3"))
        self.assertEqual(cron_runs.read_cron_runs(self.home, "leeway-watch")["delivery"], cron_runs.DELIVERY_UNKNOWN)

    def test_the_rotated_log_is_read_too(self):
        self.write_run("leeway-watch", "2026-11-30_08-30-46", PRINTED_NO_AGENT)
        self.write_log(AGENT_LOG, name="agent.log.1")
        self.assertEqual(len(cron_runs.read_cron_runs(self.home, "leeway-watch")["delivery"]), 2)

    def test_delivery_lines_are_capped(self):
        self.write_run("leeway-watch", "2026-11-30_08-30-46", PRINTED_NO_AGENT)
        many = "".join(f"2026-11-30 08:31:{i:02d},000 INFO cron.scheduler: Job 'leeway-watch': retry {i}\n" for i in range(20))
        self.write_log(many)
        self.assertEqual(len(cron_runs.read_cron_runs(self.home, "leeway-watch")["delivery"]), cron_runs.DELIVERY_MAX_LINES)

    def test_a_long_report_is_cut(self):
        long = PRINTED_NO_AGENT + "x" * (cron_runs.TEXT_MAX_CHARS + 100)
        self.write_run("leeway-watch", "2026-11-30_08-30-46", long)
        run = cron_runs.read_cron_runs(self.home, "leeway-watch")["run"]
        self.assertEqual(len(run["text"]), cron_runs.TEXT_MAX_CHARS)
        self.assertTrue(run["truncated"])

    def test_limit_bounds_the_stamp_list_not_the_total(self):
        for hour in range(12):
            self.write_run("stall-watch", f"2026-11-30_{hour:02d}-00-00", SILENT_NO_AGENT)
        result = cron_runs.read_cron_runs(self.home, "stall-watch", on="2026-11-30", limit=3)
        self.assertEqual(len(result["runs"]), 3)
        self.assertEqual(result["total"], 12)
        self.assertEqual(len(cron_runs.read_cron_runs(self.home, "stall-watch", limit=999)["runs"]), 12)

    def test_files_that_are_not_run_documents_are_ignored(self):
        folder = self.cron / "output" / "leeway-watch"
        folder.mkdir(parents=True)
        (folder / "notes.md").write_text("x", encoding="utf-8")
        (folder / "2026-11-30_08-30-46.txt").write_text("x", encoding="utf-8")
        self.assertEqual(cron_runs.read_cron_runs(self.home, "leeway-watch")["total"], 0)

    def test_an_unreadable_roster_reads_as_off_the_roster(self):
        (self.cron / "jobs.json").write_text("{not json", encoding="utf-8")
        self.assertFalse(cron_runs.read_cron_runs(self.home, "leeway-watch")["on_roster"])

    def test_malformed_arguments_are_refused_before_any_read(self):
        for bad in ("../../etc", "leeway/watch", "", "Leeway", ".hidden", "a" * 65, None):
            with self.assertRaises(cron_runs.InvalidArgument, msg=repr(bad)):
                cron_runs.read_cron_runs(self.home, bad)
        for bad in ("2026-11-30/../x", "30-11-2026", "2026-11-30_8", "today", "2026-11-30_08-30-46-1"):
            with self.assertRaises(cron_runs.InvalidArgument, msg=repr(bad)):
                cron_runs.read_cron_runs(self.home, "leeway-watch", on=bad)
        with self.assertRaises(cron_runs.InvalidArgument):
            cron_runs.read_cron_runs(self.home, "leeway-watch", limit="many")

    @unittest.skipIf(os.geteuid() == 0, "root reads a mode-000 file")
    def test_an_unreadable_run_document_raises(self):
        path = self.write_run("leeway-watch", "2026-11-30_08-30-46", PRINTED_NO_AGENT)
        path.chmod(0)
        try:
            with self.assertRaises(OSError):
                cron_runs.read_cron_runs(self.home, "leeway-watch")
        finally:
            path.chmod(0o600)


if __name__ == "__main__":
    unittest.main()

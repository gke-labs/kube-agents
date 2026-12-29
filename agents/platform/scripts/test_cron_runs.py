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

import chat_delivery_watch  # noqa: E402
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
            "skills": [],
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


SCRIPT_FAILED = """# Cron Job: Topology Skew & Leeway Watch

**Job ID:** leeway-watch
**Run Time:** 2026-11-30 08:30:46
**Mode:** no_agent (script)
**Status:** script failed

Traceback (most recent call last):
RuntimeError: leeway exited 2
"""

BLOCKED = """# Cron Job: Security & RBAC Posture Audit

**Job ID:** compliance-audit
**Run Time:** 2026-11-30 06:22:04
**Status:** BLOCKED

The assembled prompt tripped the cron injection scanner and the agent was NOT run.
"""

NO_CHANGE = SILENT_NO_AGENT.replace("silent (empty output)", "no_change (agent run suppressed)")

AGENT_FAILED = AGENT_JOB.split("## Response", 1)[0].replace(
    "# Cron Job: Security & RBAC Posture Audit", "# Cron Job: Security & RBAC Posture Audit (FAILED)"
) + "**Error:** RuntimeError: model unreachable\n"

AGENT_NO_RESPONSE = AGENT_JOB.rsplit("## Response", 1)[0] + "## Response\n\n(No response generated)\n"

REFUSED = """# Cron Job: Security & RBAC Posture Audit

Error: config.yaml is not valid YAML
"""


class DocumentTests(unittest.TestCase):
    def test_a_no_agent_document_returns_what_the_script_printed(self):
        doc = cron_runs.read_document(PRINTED_NO_AGENT)
        self.assertEqual((doc["kind"], doc["source"]), (cron_runs.KIND_PRINTED, cron_runs.SOURCE_SCRIPT))
        self.assertEqual(
            doc["text"],
            "**1 pod placement problem on cluster platform-agent-host (still open)**\n"
            "- gmp-operator (gmp-system) on platform-agent-host: 100% of its pods in one zone; no clear cause found\n"
            "Ask me how to fix any of these. If they're still open, I'll post them again on or after 2026-12-07.",
        )

    def test_a_no_agent_script_that_printed_the_silence_marker_is_silent_not_printed(self):
        document = PRINTED_NO_AGENT.split("---\n", 1)[0] + "---\n\n[SILENT]\n"
        doc = cron_runs.read_document(document)
        self.assertEqual((doc["kind"], doc["source"], doc["text"]), (cron_runs.KIND_SILENT, cron_runs.SOURCE_SCRIPT, ""))

    def test_a_no_agent_report_that_quotes_the_marker_mid_line_is_still_printed(self):
        document = PRINTED_NO_AGENT.split("---\n", 1)[0] + "---\n\nThe check printed\nno [SILENT] marker today, so this line posts.\nDone.\n"
        doc = cron_runs.read_document(document)
        self.assertEqual(doc["kind"], cron_runs.KIND_PRINTED)

    def test_an_agent_document_returns_its_final_message_not_its_prompt(self):
        doc = cron_runs.read_document(AGENT_JOB)
        self.assertEqual((doc["kind"], doc["source"]), (cron_runs.KIND_PRINTED, cron_runs.SOURCE_FINAL_MESSAGE))
        self.assertEqual(doc["text"], "Filed the RBAC posture ledger: 2 findings, 1 new.")

    def test_silence_is_the_schedulers_reading_for_both_kinds(self):
        for document in (SILENT_NO_AGENT, SILENT_AGENT_JOB, NO_CHANGE):
            doc = cron_runs.read_document(document)
            self.assertEqual((doc["kind"], doc["text"]), (cron_runs.KIND_SILENT, ""), document[:60])

    def test_a_failed_or_blocked_run_is_failed_with_its_status_never_printed_nothing(self):
        failed = cron_runs.read_document(SCRIPT_FAILED)
        self.assertEqual((failed["kind"], failed["status"]), (cron_runs.KIND_FAILED, "script failed"))
        self.assertIn("RuntimeError: leeway exited 2", failed["text"])
        blocked = cron_runs.read_document(BLOCKED)
        self.assertEqual((blocked["kind"], blocked["status"]), (cron_runs.KIND_FAILED, "BLOCKED"))
        self.assertIn("injection scanner", blocked["text"])

    def test_an_agent_run_that_raised_returns_no_prompt(self):
        doc = cron_runs.read_document(AGENT_FAILED)
        self.assertEqual((doc["kind"], doc["status"], doc["text"]), (cron_runs.KIND_FAILED, "failed", ""))
        no_response = cron_runs.read_document(AGENT_NO_RESPONSE)
        self.assertEqual((no_response["kind"], no_response["text"]), (cron_runs.KIND_NO_RESPONSE, ""))
        for doc in (doc, no_response):
            self.assertNotIn("fleet-audit", json.dumps(doc))

    def test_a_run_its_pre_run_script_kept_asleep_is_silent(self):
        gated = ("# Cron Job: Security & RBAC Posture Audit\n\n**Job ID:** compliance-audit\n"
                 "**Run Time:** 2026-11-30 06:22:04\n\nScript gate returned `wakeAgent=false` — agent skipped.\n")
        doc = cron_runs.read_document(gated)
        self.assertEqual((doc["kind"], doc["text"]), (cron_runs.KIND_SILENT, ""))

    def test_a_run_refused_before_it_started_is_failed_with_its_error(self):
        doc = cron_runs.read_document(REFUSED)
        self.assertEqual((doc["kind"], doc["status"]), (cron_runs.KIND_FAILED, "refused"))
        self.assertIn("config.yaml is not valid YAML", doc["text"])

    def test_a_status_line_in_the_output_or_prompt_is_not_the_runs_status(self):
        report = PRINTED_NO_AGENT.replace("Ask me how", "**Status:** 3 clusters behind\nAsk me how")
        self.assertEqual(cron_runs.read_document(report)["kind"], cron_runs.KIND_PRINTED)
        answer = AGENT_JOB.replace("Filed the RBAC posture ledger", "**Status:** healthy\nFiled the RBAC posture ledger")
        doc = cron_runs.read_document(answer)
        self.assertEqual(doc["kind"], cron_runs.KIND_PRINTED)
        prompt = AGENT_JOB.replace("# fleet-audit\n", "# fleet-audit\n**Status:** <one word>\n")
        doc = cron_runs.read_document(prompt)
        self.assertEqual((doc["kind"], doc["text"]), (cron_runs.KIND_PRINTED, "Filed the RBAC posture ledger: 2 findings, 1 new."))

    def test_a_header_marker_in_the_prompt_or_response_is_not_the_runs(self):
        answer = "Filed the RBAC posture ledger: 2 findings, 1 new."
        for marker in (cron_runs.NO_AGENT_MARKER, chat_delivery_watch.SILENT_STATUS_MARKER, cron_runs.WAKE_GATE_MARKER):
            for doc in (AGENT_JOB.replace("# fleet-audit\n", f"# fleet-audit\n{marker}\n"),
                        AGENT_JOB.replace(answer, f"{marker}\n{answer}")):
                got = cron_runs.read_document(doc)
                self.assertEqual((got["kind"], got["source"]), (cron_runs.KIND_PRINTED, cron_runs.SOURCE_FINAL_MESSAGE), marker)
                self.assertTrue(got["text"].endswith(answer), marker)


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
        self.assertEqual(result["job"]["skills"], [])
        self.assertNotIn("prompt", result["job"])
        self.assertEqual(result["runs"], ["2026-11-30_08-30-46"])
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["run"]["stamp"], "2026-11-30_08-30-46")
        self.assertEqual(result["run"]["kind"], cron_runs.KIND_PRINTED)
        self.assertEqual(result["run"]["source"], cron_runs.SOURCE_SCRIPT)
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

    def test_no_saved_line_reads_as_unknown(self):
        self.write_run("leeway-watch", "2026-11-30_08-30-46", PRINTED_NO_AGENT)
        self.assertEqual(cron_runs.read_cron_runs(self.home, "leeway-watch")["delivery"], cron_runs.DELIVERY_UNKNOWN)
        self.write_log("\n".join(l for l in AGENT_LOG.splitlines() if "Output saved to" not in l))
        self.assertEqual(cron_runs.read_cron_runs(self.home, "leeway-watch")["delivery"], cron_runs.DELIVERY_UNKNOWN)

    def test_delivery_is_found_by_the_documents_path_whatever_the_log_clock_says(self):
        # The document's name is in the scheduler's time zone; the log's timestamps in the
        # process's. Hours apart, the run's own lines are still the ones returned.
        self.write_run("leeway-watch", "2026-11-30_08-30-46", PRINTED_NO_AGENT)
        self.write_log(AGENT_LOG.replace("2026-11-30 08:3", "2026-11-30 13:3"))
        delivery = cron_runs.read_cron_runs(self.home, "leeway-watch")["delivery"]
        self.assertEqual(len(delivery), 2)
        self.assertIn("delivered to chat:cron-reports", delivery[1])

    def test_a_frequent_jobs_neighbouring_runs_are_left_out(self):
        self.write_run("post-merge-check", "2026-11-30_08-05-02", PRINTED_NO_AGENT)
        log = ""
        for minute, outcome in (("55", "delivered to chat:cron-reports"), ("00", "delivered to chat:cron-reports"),
                                ("05", "delivery failed: relay answered HTTP 503"), ("10", "delivered to chat:cron-reports")):
            hour = "07" if minute == "55" else "08"
            log += (f"2026-11-30 {hour}:{minute}:01,000 INFO cron.scheduler: Output saved to: "
                    f"/opt/data/profiles/platform/cron/output/post-merge-check/2026-11-30_{hour}-{minute}-0{2 if minute == '05' else 1}.md\n"
                    f"2026-11-30 {hour}:{minute}:03,000 INFO cron.scheduler: Job 'post-merge-check': {outcome}\n")
        self.write_log(log)
        delivery = cron_runs.read_cron_runs(self.home, "post-merge-check")["delivery"]
        self.assertEqual(len(delivery), 2, delivery)
        self.assertIn("2026-11-30_08-05-02.md", delivery[0])
        self.assertIn("delivery failed", delivery[1])

    def test_the_rotated_log_is_read_too(self):
        self.write_run("leeway-watch", "2026-11-30_08-30-46", PRINTED_NO_AGENT)
        self.write_log(AGENT_LOG, name="agent.log.1")
        self.assertEqual(len(cron_runs.read_cron_runs(self.home, "leeway-watch")["delivery"]), 2)

    def test_the_next_runs_lines_are_left_out_even_inside_the_window(self):
        # A job every two minutes: its next run saves and delivers well inside the window.
        self.write_run("kanban-block-recheck", "2026-11-30_08-00-01", PRINTED_NO_AGENT)
        out = "/opt/data/profiles/platform/cron/output/kanban-block-recheck"
        self.write_log(
            f"2026-11-30 08:00:02,000 INFO cron.scheduler: Output saved to: {out}/2026-11-30_08-00-01.md\n"
            "2026-11-30 08:00:03,000 INFO cron.scheduler: Job 'kanban-block-recheck': delivered to chat:cron-reports\n"
            f"2026-11-30 08:02:02,000 INFO cron.scheduler: Output saved to: {out}/2026-11-30_08-02-01.md\n"
            "2026-11-30 08:02:03,000 INFO cron.scheduler: Job 'kanban-block-recheck': delivery failed: relay down\n"
        )
        delivery = cron_runs.read_cron_runs(self.home, "kanban-block-recheck", on="2026-11-30_08-00")["delivery"]
        self.assertEqual(len(delivery), 2, delivery)
        self.assertNotIn("delivery failed", " ".join(delivery))

    def test_delivery_lines_are_capped(self):
        self.write_run("leeway-watch", "2026-11-30_08-30-46", PRINTED_NO_AGENT)
        many = AGENT_LOG.splitlines()[1] + "\n" + "".join(
            f"2026-11-30 08:32:{i:02d},000 INFO cron.scheduler: Job 'leeway-watch': retry {i}\n" for i in range(20))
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
        (folder / "2026-11-30_08-30-46\n.md").write_text("x", encoding="utf-8")
        self.assertEqual(cron_runs.read_cron_runs(self.home, "leeway-watch")["total"], 0)

    def test_an_unreadable_roster_reads_as_off_the_roster(self):
        (self.cron / "jobs.json").write_text("{not json", encoding="utf-8")
        self.assertFalse(cron_runs.read_cron_runs(self.home, "leeway-watch")["on_roster"])

    def test_malformed_arguments_are_refused_before_any_read(self):
        for bad in ("../../etc", "leeway/watch", "", "Leeway", ".hidden", "a" * 65, None, "leeway-watch\n"):
            with self.assertRaises(cron_runs.InvalidArgument, msg=repr(bad)):
                cron_runs.read_cron_runs(self.home, bad)
        for bad in ("2026-11-30/../x", "30-11-2026", "2026-11-30_8", "today", "2026-11-30_08-30-46-1", "2026-11-30\n"):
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

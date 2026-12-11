"""The ci-health tick refreshes the Validated page with the rest of the dashboard, unattended.

collect.py's --validated-capabilities reads the lane into data.json on the 15-minute
tick (a tick whose lane builds have not moved costs two listings), render.py writes
validated.html, and publish.py ships it to the private dashboard bucket with every
other page. No step of its own runs or uploads it.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci-health.yml"
JOB = "refresh-and-adjudicate"
TICK_CRON = "*/15 * * * *"
COLLECT_RE = re.compile(r"python3\s+scripts/eval_dashboard/collect\.py\b")
FLAG = "--validated-capabilities"
RETIRED = ("validated_capabilities_view.py", "validated-capabilities-view.json")
PRIVATE_BUCKET = "gs://kube-agents-dashboards/"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps() -> list[dict]:
    return _workflow()["jobs"][JOB]["steps"]


class ValidatedPageWiringTest(unittest.TestCase):
    def test_the_tick_runs_on_its_15_minute_schedule(self):
        on = _workflow().get("on") or _workflow().get(True)
        self.assertIn(TICK_CRON, [entry["cron"] for entry in on["schedule"]])

    def test_the_collect_step_reads_the_lane(self):
        collects = [s for s in _steps() if COLLECT_RE.search(s.get("run") or "")]
        self.assertEqual(len(collects), 1)
        self.assertIn(FLAG, collects[0]["run"])

    def test_no_step_runs_or_uploads_the_page_on_its_own(self):
        for step in _steps():
            for name in RETIRED:
                with self.subTest(step=step.get("name"), name=name):
                    self.assertNotIn(name, step.get("run") or "")

    def test_the_dashboard_bucket_is_the_private_one(self):
        self.assertTrue(_workflow()["env"]["DASHBOARD_BUCKET"].startswith(PRIVATE_BUCKET))


if __name__ == "__main__":
    unittest.main()

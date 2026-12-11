"""The ci-health tick refreshes the private Validated Capabilities view once a day, unattended.

The refresh-and-adjudicate job runs every 15 minutes; `validated_capabilities_view.py due`
says whether the day's view is owed, and only then do `fetch` and `write` run. The view
holds per-case tallies, so it goes only to the private dashboard bucket. A failure in
any of its steps must not cancel the health verdict the rest of the job computes.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci-health.yml"
JOB = "refresh-and-adjudicate"
VIEW_SCRIPT = "validated_capabilities_view.py"
TICK_CRON = "*/15 * * * *"
DASHBOARD_BUCKET_ENV = "DASHBOARD_BUCKET"
PRIVATE_BUCKET = "gs://kube-agents-dashboards/"
GS_URL_RE = re.compile(r"gs://[^\s\"']+")
UPLOAD_RE = re.compile(r"(gcloud\s+storage\s+cp|gsutil\s+cp|publish\.py)[^\n]*")
VIEW_FILES = ("validated-capabilities-view.json", "validated.html")
VERSION_LITERAL_RE = re.compile(r"--release\s+[\"']?v?\d+\.\d+\.\d+")


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _view_steps() -> list[dict]:
    steps = _workflow()["jobs"][JOB]["steps"]
    return [s for s in steps if VIEW_SCRIPT in (s.get("run") or "")]


def _view_file_steps() -> list[dict]:
    """Every step that runs the view or moves one of its files."""
    steps = _workflow()["jobs"][JOB]["steps"]
    return [s for s in steps if any(m in (s.get("run") or "") for m in (VIEW_SCRIPT, *VIEW_FILES))]


def _step_running(verb: str) -> dict:
    pattern = re.compile(rf"{re.escape(VIEW_SCRIPT)}\s+{verb}\b")
    found = [s for s in _view_steps() if pattern.search(s["run"])]
    if len(found) != 1:
        raise AssertionError(f"expected one {JOB} step running `{VIEW_SCRIPT} {verb}`, found {len(found)}")
    return found[0]


class ValidatedCapabilitiesViewWiringTest(unittest.TestCase):
    def test_the_tick_runs_on_its_15_minute_schedule(self):
        on = _workflow().get("on") or _workflow().get(True)
        crons = [entry["cron"] for entry in on["schedule"]]
        self.assertIn(TICK_CRON, crons)

    def test_due_fetch_and_write_each_run_in_the_tick_job(self):
        for verb in ("due", "fetch", "write"):
            with self.subTest(verb=verb):
                _step_running(verb)

    def test_fetch_and_write_run_only_when_due_says_so(self):
        due = _step_running("due")
        self.assertIn("id", due, "the due step needs an id for later steps to read its output")
        self.assertIn("GITHUB_OUTPUT", due["run"])
        for verb in ("fetch", "write"):
            with self.subTest(verb=verb):
                condition = str(_step_running(verb).get("if", ""))
                self.assertIn(f"steps.{due['id']}.outputs.due", condition)

    def test_the_steps_are_ordered_due_then_fetch_then_write(self):
        steps = _workflow()["jobs"][JOB]["steps"]
        index = {verb: steps.index(_step_running(verb)) for verb in ("due", "fetch", "write")}
        self.assertLess(index["due"], index["fetch"])
        self.assertLess(index["fetch"], index["write"])

    def test_no_view_step_can_fail_the_job(self):
        self.assertTrue(_view_steps(), "no step runs the view")
        for step in _view_steps():
            with self.subTest(step=step.get("name")):
                self.assertIs(step.get("continue-on-error"), True)
                self.assertIsInstance(step.get("timeout-minutes"), int)

    def test_the_release_is_found_not_written_in(self):
        self.assertTrue(_view_steps(), "no step runs the view")
        for step in _view_steps():
            with self.subTest(step=step.get("name")):
                self.assertIsNone(VERSION_LITERAL_RE.search(step["run"]))

    def test_the_view_is_uploaded_only_to_the_private_dashboard_bucket(self):
        bucket = _workflow()["env"][DASHBOARD_BUCKET_ENV]
        self.assertTrue(bucket.startswith(PRIVATE_BUCKET))
        lines = [m.group(0) for step in _view_file_steps() for m in UPLOAD_RE.finditer(step["run"])]
        self.assertTrue(lines, "no step uploads the view")
        for line in lines:
            with self.subTest(line=line):
                self.assertIn(f"${DASHBOARD_BUCKET_ENV}", line.replace("${", "$").replace("}", ""))
                for url in GS_URL_RE.findall(line):
                    self.assertTrue(url.startswith(PRIVATE_BUCKET), url)


if __name__ == "__main__":
    unittest.main()

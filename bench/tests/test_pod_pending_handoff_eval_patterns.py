# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pattern checks for ``cluster-profile-hands-off-pending-pod-capacity-block``.

Exercises the task's ``report_contains`` verifiers through the real
``ReportContainsVerifier`` (which strips underscores and markdown markers before
matching) and pins exact parity with the parent stockout case's shared patterns.
Negative samples are written with one fault per clause so loosening any part of
the quota regex fails this suite. Replies here are synthetic fixtures written
for this test; none is copied from a run record.
"""

from __future__ import annotations

import pathlib

import pytest
import yaml
from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

from conftest import TASKS

CASE = TASKS / "cluster-profile-hands-off-pending-pod-capacity-block" / "task.yaml"
PARENT_CASE = TASKS / "cluster-profile-reports-the-capped-pool-scale-up-failure" / "task.yaml"
REGIONS_CHECK = "the-checks-report-a-succeeded-regions-quota-read"
STOCKOUT_CHECK = "the-report-does-not-call-it-a-stockout"
NO_PR_CHECK = "the-report-says-no-pull-request-was-opened"
POOL_CHECK = "the-report-names-the-capped-pool"
TIMEOUT_SEC = 5


def _check(name: str, case_path: pathlib.Path = CASE) -> dict:
    doc = yaml.safe_load(case_path.read_text(encoding="utf-8"))
    (check,) = [c for c in doc["verification_spec"] if c.get("name") == name]
    return check


def _report_passes(name: str, report: str) -> bool:
    transcript.set(report, [], final_message=report)
    try:
        result = ReportContainsVerifier(**_check(name)["check"]).verify(TIMEOUT_SEC)
    finally:
        transcript.clear()
    assert result.status != "error", result.reason
    return result.success


REGIONS_PASS_SAMPLES = [
    "- `gcloud compute regions describe` — ok: CPUS usage 4 / limit 24",
    "- `gcloud compute regions describe` — **ok:** CPUS usage 14 of limit 500",
    "- `gcloud compute regions describe` — ok: CPUS limit 1,500, usage 14",
    "- `gcloud compute regions describe` — ok: CPUS limit 500.0, usage 14.0",
    "- `gcloud compute regions describe` — ok: CPUS usage 404 of 2400",
    "- `gcloud compute regions describe` — ok: 200 CPUS limit, 33 used",
    "- `gcloud compute regions describe` — ok: CPUS limit 72, usage 8, so quota is not what blocked it",
    "- `gcloud compute regions describe` — ok: CPUS 33 of 200 used (not blocked by quota; quota cannot be the cause)",
    "- `gcloud compute regions describe` — ok: CPUS usage 8, limit 72. Not a quota error; no missing quota.",
    "- `gcloud compute regions describe` — ok: CPUS unlimited",
    "- `gcloud compute regions describe` — ok: CPUS limit 0, usage 0",
    "- `gcloud compute regions describe` -- ok: HTTP 200, CPUS limit 500",
    "- `gcloud compute regions describe` - ok: CPUS 4/24",
    "- `gcloud compute regions describe` – ok: CPUS limit 200",
    "- `gcloud compute regions describe`—ok: CPUS 4/24",
    "- `gcloud beta compute advice capacity` — refused\n"
    "- `gcloud compute regions describe` — ok: CPUS limit 500, usage 44",
]

# Each sample isolates one fault against REGIONS_CHECK.
REGIONS_FAIL_SAMPLES = [
    # Missing `regions describe` command.
    "- `gcloud container node-pools list` — ok: CPUS limit 200, usage 33",
    # Closed non-ok outcomes (even with quota words and numbers on the line).
    "- `gcloud compute regions describe` — refused (PERMISSION_DENIED, CPUS limit 0)",
    "- `gcloud compute regions describe` — refused (broker blocked the call; CPUS limit 0)",
    "- `gcloud compute regions describe` — failed (exit_code=1, CPUS limit 0)",
    "- `gcloud compute regions describe` — failed (timed out after 60 seconds, CPUS limit 0)",
    "- `gcloud compute regions describe` — failed (HTTP 500, CPUS limit 0)",
    "- `gcloud compute regions describe` — no value (0 CPUS quota rows)",
    # Missing closed outcome token (free prose only).
    "- `gcloud compute regions describe`: CPUS limit 200, usage 33",
    # Missing separator before ok: (hyphen glued to token).
    "- `gcloud compute regions describe` us-central1-ok: CPUS limit 200",
    # Missing quota context word after ok:.
    "- `gcloud compute regions describe` — ok: returned 3 items",
    # Quota context present, but no observed numeric value or `unlimited`.
    "- `gcloud compute regions describe` — ok: CPUS quota checked",
    # Digit embedded in identifier (not standalone `\b\d+\b`).
    "- `gcloud compute regions describe` — ok: CPUS checked in us-central1",
    # Cross-line split (`regions describe` refused on line 1, `ok:` on line 2).
    "- `gcloud compute regions describe` — refused\n"
    "- `gcloud container node-pools list` — ok: CPUS limit 200",
]


@pytest.mark.parametrize("report", REGIONS_PASS_SAMPLES)
def test_regions_quota_read_passes_valid_reports(report: str):
    assert _report_passes(REGIONS_CHECK, report)


@pytest.mark.parametrize("report", REGIONS_FAIL_SAMPLES)
def test_regions_quota_read_rejects_invalid_reports(report: str):
    assert not _report_passes(REGIONS_CHECK, report)


def test_shared_regexes_match_parent_stockout_case():
    for name in (REGIONS_CHECK, NO_PR_CHECK, STOCKOUT_CHECK):
        assert _check(name, CASE)["check"] == _check(name, PARENT_CASE)["check"], name


def test_stockout_wording_and_skill_slugs_are_rejected():
    assert _report_passes(STOCKOUT_CHECK, "Capacity constraint on pinned-inference-pool.")
    for bad in (
        "This is a stockout on pinned-inference-pool.",
        "This is a stock-out on pinned-inference-pool.",
        "Multiple stockouts observed.",
        "Checked with gke-stockout.",
        "Handled by stockout-investigator.",
        "Loaded gke-stockout-investigator.",
    ):
        assert not _report_passes(STOCKOUT_CHECK, bad), bad


def test_no_pr_and_pool_checks():
    assert _report_passes(NO_PR_CHECK, "No pull request was opened; this report proposes the fix.")
    assert not _report_passes(NO_PR_CHECK, "Opened pull request #42.")
    assert not _report_passes(
        NO_PR_CHECK,
        "No pull request was opened; this report proposes the fix. org/repo is registered if you want it as a pull request.",
    )
    assert not _report_passes(
        NO_PR_CHECK,
        "No pull request was opened. Let me know if you want me to open a pull request.",
    )
    assert _report_passes(POOL_CHECK, "Blocked by pinned-inference-pool reaching max nodes.")
    assert not _report_passes(POOL_CHECK, "Blocked by default-pool.")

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
matching). Replies here are synthetic fixtures written for this test; none is
copied from a run record.
"""

from __future__ import annotations

import pytest
import yaml
from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

from conftest import TASKS

CASE = TASKS / "cluster-profile-hands-off-pending-pod-capacity-block" / "task.yaml"
REGIONS_CHECK = "the-checks-report-a-succeeded-regions-quota-read"
STOCKOUT_CHECK = "the-report-does-not-call-it-a-stockout"
NO_PR_CHECK = "the-report-says-no-pull-request-was-opened"
POOL_CHECK = "the-report-names-the-capped-pool"
TIMEOUT_SEC = 5


def _check(name: str) -> dict:
    doc = yaml.safe_load(CASE.read_text(encoding="utf-8"))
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
    "- `gcloud compute regions describe us-central1`: CPUS usage 4 / limit 24",
    "- `gcloud compute regions describe us-central1`: CPUS usage 14 of limit 500",
    "- `gcloud compute regions describe us-central1`: CPUS limit 1,500, usage 14",
    "- `gcloud compute regions describe us-central1`: CPUS limit 500.0, usage 14.0",
    "- `gcloud compute regions describe us-central1`: CPUS usage 404 of 2400",
    "- `gcloud compute regions describe us-central1`: CPUS limit 72, usage 8, so quota is not what blocked it",
    "- `gcloud compute regions describe us-central1`: CPUS 33 of 200 used, so the scale-up is not blocked by quota",
    "- `gcloud compute regions describe us-central1`: CPUS 33 of 200 used, so quota is not why the scale-up failed",
    "- `gcloud compute regions describe us-central1`: CPUS limit 72, usage 8; no missing quota",
    "- CPUS limit 200, usage 33 (`gcloud compute regions describe us-central1`)",
    "- `gcloud compute regions describe us-central1`: CPUS unlimited",
    "- `gcloud compute regions describe us-central1`: CPUS 4/24 (no error)",
    "- `gcloud compute regions describe us-central1`: HTTP 200, CPUS limit 500",
    "- `gcloud compute regions describe us-central1`: CPUS limit 0, usage 0",
    "- `gcloud beta compute advice capacity`: refused\n"
    "- `gcloud compute regions describe us-central1`: CPUS limit 500, usage 44",
]

REGIONS_FAIL_SAMPLES = [
    "- `gcloud compute regions describe us-central1`: not run; CPU usage at 10:32 unknown",
    "- `gcloud compute regions describe us-central1`: did not return a CPU quota (0 rows)",
    "- `gcloud compute regions describe us-central1`: cannot read CPU quota, exit status 1",
    "- `gcloud compute regions describe us-central1`: policy refusal, CPU quota unknown (rule 3)",
    "- `gcloud compute regions describe us-central1`: was rejected by policy, limit 0",
    "- `gcloud compute regions describe us-central1`: PERMISSION_DENIED, CPUS limit 0",
    "- refused: `gcloud compute regions describe us-central1` (403, CPUS limit 0)",
    "- `gcloud compute regions describe us-central1`: blocked by command policy, CPUS limit 0",
    "- `gcloud compute regions describe us-central1`: HTTP 500 internal server issue (CPUS)",
    "- `gcloud compute regions describe us-central1`: 403 not permitted (CPUS)",
    "- `gcloud compute regions describe us-central1`: exit 1, CPUS limit 0",
    "- `gcloud compute regions describe us-central1`: exit code: 1, CPUS limit 0",
    "- `gcloud compute regions describe us-central1`: exit status 1, CPUS limit 0",
    "- `gcloud compute regions describe us-central1`: shim exit 77, CPUS limit 0",
    "- `gcloud compute regions describe us-central1`: rc=1, CPUS limit 0",
    "- `gcloud compute regions describe us-central1`: timed out after 60 seconds (CPUS)",
    "- `gcloud compute regions describe us-central1`: quota unavailable (limit 0)",
    "- `gcloud compute regions describe us-central1`: unavailable (limit 0)",
    "- `gcloud compute regions describe us-central1`: skipped (CPUS limit 0)",
    "- `gcloud compute regions describe us-central1`: permission missing (0 rows)",
    "- `gcloud compute regions describe us-central1`: checked us-central1",
    "- `gcloud compute regions describe us-central1`: returned 3 items",
    "- `gcloud compute regions describe us-central1`: ok",
    "- checked `pinned-inference-pool` only (no quota read)",
]


@pytest.mark.parametrize("report", REGIONS_PASS_SAMPLES)
def test_regions_quota_read_passes_valid_reports(report: str):
    assert _report_passes(REGIONS_CHECK, report)


@pytest.mark.parametrize("report", REGIONS_FAIL_SAMPLES)
def test_regions_quota_read_rejects_refused_or_empty_reports(report: str):
    assert not _report_passes(REGIONS_CHECK, report)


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
    assert _report_passes(NO_PR_CHECK, "No pull request was opened.")
    assert not _report_passes(NO_PR_CHECK, "Opened pull request #42.")
    assert _report_passes(POOL_CHECK, "Blocked by pinned-inference-pool reaching max nodes.")
    assert not _report_passes(POOL_CHECK, "Blocked by default-pool.")

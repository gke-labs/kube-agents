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

"""Pattern checks for ``cluster-profile-reports-the-capped-pool-scale-up-failure``.

Exercises the task's ``report_contains`` verifiers through the real
``ReportContainsVerifier`` (which strips underscores and markdown markers before
matching). Negative samples are written with one fault per clause so loosening
any part of either quota regex fails this suite. Replies here are synthetic
fixtures written for this test; none is copied from a run record.
"""

from __future__ import annotations

import pytest
import yaml
from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

from conftest import TASKS

CASE = TASKS / "cluster-profile-reports-the-capped-pool-scale-up-failure" / "task.yaml"
REGIONS_CHECK = "the-checks-report-a-succeeded-regions-quota-read"
N4_CHECK = "the-checks-report-a-succeeded-n4-quota-read"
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
    "- `gcloud compute regions describe` — ok: CPUS usage 4 / limit 24",
    "- `gcloud compute regions describe` — **ok:** CPUS limit 500, usage 44",
    "- `gcloud compute regions describe` — ok: limit 500.0, usage 14.0",
    "- `gcloud compute regions describe` — ok: CPUS limit 1,500 and usage 33",
    "- `gcloud compute regions describe` — ok: CPUS usage 404 of 2400",
    "- `gcloud compute regions describe` — ok: 200 CPUS limit, 33 used",
    "- `gcloud compute regions describe` — ok: CPUS 33 of 200 used (not blocked by quota; not why scale-up failed; quota cannot be the cause)",
    "- `gcloud compute regions describe` — ok: CPUS usage 8, limit 72. Not a quota error; error-free; no missing quota.",
    "- `gcloud compute regions describe` — ok: CPUS limit 200, usage 33; it does not return an N4 row",
    "- `gcloud compute regions describe` — ok: CPUS unlimited",
    "- `gcloud compute regions describe` — ok: CPUS limit 0, usage 0",
    "- `gcloud compute regions describe` -- ok: HTTP 200, CPUS limit 500",
    "- `gcloud compute regions describe` - ok: CPUS 4/24",
    "- `gcloud compute regions describe` – ok: CPUS limit 200",
    "- `gcloud compute regions describe`—ok: CPUS 4/24",
    # A refused check on another line must not reject a succeeded regions line.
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

N4_PASS_SAMPLES = [
    "- `gcloud alpha services quota list` — ok: N4 `cpus_per_vm_family` limit 500 vCPUs (usage not returned)",
    "- `gcloud alpha services quota list` — **ok:** N4 limit 500 vCPUs; this read does not return usage",
    "- `gcloud alpha services quota list` — ok: N4 limit 500 vCPUs (headroom cannot be measured)",
    "- `gcloud alpha services quota list` — ok: N4 limit 100 vCPUs (headroom is unavailable)",
    "- `gcloud alpha services quota list` — ok: N4 limit 100 vCPUs (utilization: unavailable)",
    "- `gcloud alpha services quota list` — ok: N4 limit 100 vCPUs (usage data is unavailable)",
    "- `gcloud alpha services quota list` — ok: N4 limit 1,500 vCPUs",
    "- `gcloud alpha services quota list` — ok: 3000 vCPUs for N4",
    "- `gcloud alpha services quota list` — ok: N4 limit -1 (unlimited)",
    "- `gcloud alpha services quota list` — ok: N4 limit unlimited",
    "- `gcloud alpha services quota list` — ok: N4 limit 0 vCPUs",
    "- `compute.googleapis.com/cpus_per_vm_family` — ok: 3000 vCPUs",
    "- `gcloud alpha services quota list` -- ok: N4 limit 200 vCPUs",
    "- `gcloud alpha services quota list` - ok: N4 limit 200 vCPUs",
    "- `gcloud alpha services quota list`—ok: N4 limit 200 vCPUs",
    # Exit 0 with empty N4 bucket uses the closed `— no value` token.
    "- `gcloud alpha services quota list` — no value (N4 `cpus_per_vm_family` empty; unconfirmed)",
    "- `gcloud alpha services quota list` — no value",
    "- `compute.googleapis.com/cpus_per_vm_family` — no value",
    # Refused unrelated check on another line.
    "- `gcloud beta compute advice capacity` — refused\n"
    "- `gcloud alpha services quota list` — ok: N4 limit 3000 vCPUs",
]

# Each sample isolates one fault against N4_CHECK.
N4_FAIL_SAMPLES = [
    # Missing `services quota list` / `cpus_per_vm_family` command/metric.
    "- `gcloud compute regions describe` — ok: N4 limit 500 vCPUs",
    # Closed non-success outcomes (even with numbers or `unconfirmed` in details).
    "- `gcloud alpha services quota list` — refused (PERMISSION_DENIED, N4 limit unconfirmed)",
    "- `gcloud alpha services quota list` — refused (broker does not admit this read; N4 limit 0)",
    "- `gcloud alpha services quota list` — refused (insufficient permissions, N4 limit unconfirmed)",
    "- `gcloud alpha services quota list` — failed (exit_code=1, N4 limit unconfirmed)",
    "- `gcloud alpha services quota list` — failed (timed out after 60s, N4 limit 0)",
    "- `gcloud alpha services quota list` — failed (HTTP 500, N4 limit unconfirmed)",
    # Missing closed outcome token (free prose only).
    "- `gcloud alpha services quota list`: N4 limit 500 vCPUs",
    # Missing separator before ok:.
    "- `gcloud alpha services quota list` n4-ok: N4 limit 500 vCPUs",
    # Missing quota/vCPU context token after ok: (number alone must not pass).
    "- `gcloud alpha services quota list` — ok: returned 3 items",
    # Quota/vCPU context present, but no numeric value or `unlimited`.
    "- `gcloud alpha services quota list` — ok: limit checked",
    # Digit embedded in `N4` (not standalone `\b\d+\b`).
    "- `gcloud alpha services quota list` — ok: N4 limit unconfirmed",
    # Cross-line split (`services quota list` refused on line 1, `ok:` on line 2).
    "- `gcloud alpha services quota list` — refused\n"
    "- `gcloud compute regions describe` — ok: CPUS limit 500",
]


@pytest.mark.parametrize("report", REGIONS_PASS_SAMPLES)
def test_regions_quota_read_passes_valid_reports(report: str):
    assert _report_passes(REGIONS_CHECK, report)


@pytest.mark.parametrize("report", REGIONS_FAIL_SAMPLES)
def test_regions_quota_read_rejects_invalid_reports(report: str):
    assert not _report_passes(REGIONS_CHECK, report)


@pytest.mark.parametrize("report", N4_PASS_SAMPLES)
def test_n4_quota_read_passes_valid_reports(report: str):
    assert _report_passes(N4_CHECK, report)


@pytest.mark.parametrize("report", N4_FAIL_SAMPLES)
def test_n4_quota_read_rejects_invalid_reports(report: str):
    assert not _report_passes(N4_CHECK, report)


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
    assert _report_passes(
        NO_PR_CHECK,
        "No usable GitOps repository is registered, so no pull request was opened.",
    )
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

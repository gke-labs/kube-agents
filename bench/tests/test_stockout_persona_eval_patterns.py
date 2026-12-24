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
matching), extracts and checks the example bullets from
``gke-stockout-investigator/SKILL.md`` so the skill and eval patterns cannot
drift, and isolates one fault per negative sample so loosening any clause of
either line-grammar regex fails this suite. Replies here are synthetic fixtures
written for this test; none is copied from a run record.
"""

from __future__ import annotations

import pathlib

import pytest
import yaml
from kube_agents_bench import transcript
from kube_agents_bench.verifiers import ReportContainsVerifier

from conftest import TASKS

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SKILL_MD = (
    REPO_ROOT / "agents" / "cluster" / "persona" / "skills" / "gke-stockout-investigator" / "SKILL.md"
)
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
    "- `gcloud compute regions describe` — found: CPUS limit 72, usage 8",
    "- `gcloud compute regions describe` — **found:** CPUS limit 500, usage 44",
    "- `gcloud compute regions describe` — found: 8 of 72 vCPUs used",
    "- `gcloud compute regions describe` — found: 8/72 vCPU",
    "- `gcloud compute regions describe` — found: `E2_CPUS` 8 of 24 used",
    "- `gcloud compute regions describe` (`CPUS`) — found: 8 of 72 used",
    "- `gcloud compute regions describe` — found: 33 of 200 used",
    "- `gcloud compute regions describe` — found: 500",
    "- `gcloud compute regions describe` — found: CPUS limit 1,500 and usage 33",
    "- `gcloud compute regions describe` — found: CPUS usage 404 of 2400",
    "- `gcloud compute regions describe` — found: CPUS unlimited",
    "- `gcloud compute regions describe` — found: CPUS limit 0, usage 0",
    "- `gcloud compute regions describe` — found: CPUS usage 0, limit 72 (all rows checked)",
    "- `gcloud compute regions describe` — found: CPUS usage 0, limit 72 (all results checked)",
    "- `gcloud compute regions describe` — found: CPUS usage 0 in all results",
    "- `gcloud compute regions describe` — found: CPUS limit 72 usage 0 in results",
    "- `gcloud compute regions describe` — found: CPUS usage 0 for all items",
    "- `gcloud compute regions describe` — found: CPUS usage 0 across quota entries (limit 72)",
    "- `gcloud compute regions describe` — found: 0 CPUS used of 72 in region results",
    "- `gcloud compute regions describe` — found: 72 limit and 0 used in quota items",
    "- `gcloud compute regions describe` — found: CPUS limit 72, 0 in results",
    "- `gcloud compute regions describe` — found: CPUS limit 72, 0 for all items",
    "- `gcloud compute regions describe` — found: CPUS limit 72, 0 across quota entries",
    "- `gcloud compute regions describe` — found: CPUS limit 72, 0 used quota items",
    "- `gcloud compute regions describe` — found: CPUS limit 500 error-free",
    "- `gcloud compute regions describe` — found: CPUS limit 500 - error-free",
    "- `gcloud compute regions describe` — found: CPUS limit 500 (errors: 0)",
    "- `gcloud compute regions describe` — found: CPUS limit 500 errors=0",
    "- `gcloud compute regions describe` — found: CPUS limit 500 errors 0",
    "- `gcloud compute regions describe` — found: CPUS no error (500)",
    "- `gcloud compute regions describe` — found: CPUS no error (500 limit)",
    "- `gcloud compute regions describe` — found: CPUS quota check (not an error: 500 limit)",
    "- `gcloud compute regions describe` — found: CPUS quota check (not an error: 500 of 600)",
    "- `gcloud compute regions describe` — found: CPUS status (500 of 600 used)",
    "- `gcloud compute regions describe` — found: CPUS status (500 limit)",
    "- `gcloud compute regions describe` — found: CPUS usage unavailable (500 limit)",
    "- `gcloud compute regions describe` — found: CPUS usage unavailable (500 of 600 used)",
    "- `gcloud compute regions describe` — found: CPUS limit 72, usage 8 (c3-standard-4 in us-central1)",
    "- `gcloud compute regions describe` — found: CPUS usage 404, not a quota error (limit 2400)",
    "- `gcloud compute regions describe` -- found: HTTP 200, CPUS limit 500",
    "- `gcloud compute regions describe` - found: CPUS 4/24",
    "- `gcloud compute regions describe` – found: CPUS limit 200",
    "- `gcloud compute regions describe`—found: CPUS 4/24",
    "- `gcloud compute regions describe` — found: CPUS usage 8, limit 72. Not a quota error; error-free.",
    "- `gcloud compute regions describe` — found: CPUS limit 72, usage 8, so quota is not why the scale-up failed",
    # A refused check on another line must not reject a succeeded regions line.
    "- `gcloud beta compute advice capacity` — refused\n"
    "- `gcloud compute regions describe` — found: CPUS limit 500, usage 44",
]

# Each sample isolates one fault against REGIONS_CHECK.
REGIONS_FAIL_SAMPLES = [
    # Missing `regions describe` command.
    "- `gcloud container node-pools list` — found: CPUS limit 200, usage 33",
    # Closed non-found outcomes.
    "- `gcloud compute regions describe` — refused (PERMISSION_DENIED, CPUS limit 0)",
    "- `gcloud compute regions describe` — failed (exit_code=1, CPUS limit 0)",
    "- `gcloud compute regions describe` — no value: 0 CPUS quota rows",
    # Retired `ok:` outcome word.
    "- `gcloud compute regions describe` — ok: CPUS limit 200, usage 33",
    # Missing colon after `found`.
    "- `gcloud compute regions describe` — found CPUS limit 200",
    # Missing closed outcome token (free prose only).
    "- `gcloud compute regions describe`: CPUS limit 200, usage 33",
    # Glued hyphen (no separator).
    "- `gcloud compute regions describe` us-central1-found: CPUS limit 200",
    # No value after `found:` (including `found: not found`).
    "- `gcloud compute regions describe` — found: CPUS quota checked",
    "- `gcloud compute regions describe` — found: not found",
    # Digit embedded in identifier (not standalone `\b\d+\b`).
    "- `gcloud compute regions describe` — found: CPUS checked in us-central1",
    # Single-fault gap guards between command and `found:` (dash, semicolon, second command, outcome word).
    "- `gcloud compute regions describe` — checked — found: CPUS 5",
    "- `gcloud compute regions describe`; node-pools list — found: limit 1",
    "- `gcloud compute regions describe` and `gcloud compute reservations list` — found: 3",
    "- `gcloud compute regions describe` (refused) — found: CPUS 5",
    # Two commands or preceding outcome on one line (must not wander past first outcome).
    "- `gcloud compute regions describe` — refused; `gcloud container node-pools list` — found: node limit 1",
    "- `gcloud compute regions describe` — failed, `gcloud alpha services quota list` — found: limit 24",
    "- `gcloud compute regions describe` — no value — found: limit 0 assumed",
    "- `gcloud compute regions describe` — refused (note — found: CPUS limit 0)",
    "- `gcloud alpha services quota list` — refused; `gcloud compute regions describe` — found: CPUS limit 500",
    "- `gcloud compute regions describe` — found: CPUS 4/24; `gcloud alpha services quota list` — found: 500",
    # Cross-line newline steals (single-fault wrapped value after `found:`, empty `found:` + next bullet, bare command, refused line).
    "- `gcloud compute regions describe` — found:\n  CPUS limit 72",
    "- `gcloud compute regions describe` — found:\n"
    "- `gcloud container node-pools list` — found: 2 nodes (CPUS limit 4)",
    "- `gcloud compute regions describe`\n"
    "- found: CPUS 4/24",
    "- `gcloud compute regions describe` — refused\n"
    "— found: CPUS 4/24",
    "- `gcloud compute regions describe` — refused\n"
    "- found: CPUS 4/24",
    # Post-`found:` contradiction markers (each isolated with a numeric value present).
    "- `gcloud compute regions describe` — found: CPUS refused (403)",
    "- `gcloud compute regions describe` — found: CPUS failed (500)",
    "- `gcloud compute regions describe` — found: PERMISSION_DENIED 403",
    "- `gcloud compute regions describe` — found: 403 Forbidden (permission denied)",
    "- `gcloud compute regions describe` — found: forbidden (403)",
    "- `gcloud compute regions describe` — found: unauthorized 401",
    "- `gcloud compute regions describe` — found: rejected by policy rule 3",
    "- `gcloud compute regions describe` — found: timed out after 60 seconds",
    "- `gcloud compute regions describe` — found: CPUS timeout (60 seconds)",
    "- `gcloud compute regions describe` — found: not found (404)",
    "- `gcloud compute regions describe` — found: NOT_FOUND 404",
    "- `gcloud compute regions describe` — found: not run (limit 0)",
    "- `gcloud compute regions describe` — found: CPUS quota unconfirmed (limit 0)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit-1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit (1))",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit [1])",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit_code=1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit-code=1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit: code 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit=code 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit (code 1))",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit [code 1])",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit status 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit: status 2)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit (status 1))",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit status code 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit_status_code=1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit-status-code=1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit status: code 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit status=code 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit status (code 1))",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exit status [code 1])",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (exited with code 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (rc=1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (rc 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (rc (1))",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (rc [1])",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (rc(1))",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (rc[1])",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (rc( 1 ))",
    "- `gcloud compute regions describe` — found: CPUS limit 0 (rc[ 1 ])",
    "- `gcloud compute regions describe` — found: HTTP 403",
    "- `gcloud compute regions describe` — found: HTTP-403",
    "- `gcloud compute regions describe` — found: HTTP (403)",
    "- `gcloud compute regions describe` — found: HTTP [403]",
    "- `gcloud compute regions describe` — found: HTTP/1.1 403",
    "- `gcloud compute regions describe` — found: HTTP code 403",
    "- `gcloud compute regions describe` — found: HTTP-code=403",
    "- `gcloud compute regions describe` — found: HTTP: code 403",
    "- `gcloud compute regions describe` — found: HTTP=code 403",
    "- `gcloud compute regions describe` — found: HTTP (code 403)",
    "- `gcloud compute regions describe` — found: HTTP [code 403]",
    "- `gcloud compute regions describe` — found: HTTP status code 403",
    "- `gcloud compute regions describe` — found: HTTP status 403 limit 0",
    "- `gcloud compute regions describe` — found: HTTP-STATUS=403",
    "- `gcloud compute regions describe` — found: HTTP_STATUS=403",
    "- `gcloud compute regions describe` — found: status 403",
    "- `gcloud compute regions describe` — found: status-403",
    "- `gcloud compute regions describe` — found: status 403 limit 0",
    "- `gcloud compute regions describe` — found: status 503 limit 0",
    "- `gcloud compute regions describe` — found: status 403 of compute API",
    "- `gcloud compute regions describe` — found: status code 403",
    "- `gcloud compute regions describe` — found: status-code=403",
    "- `gcloud compute regions describe` — found: status_code=403",
    "- `gcloud compute regions describe` — found: status: code 403",
    "- `gcloud compute regions describe` — found: status=code 403",
    "- `gcloud compute regions describe` — found: status (code 403)",
    "- `gcloud compute regions describe` — found: status [code 403]",
    "- `gcloud compute regions describe` — found: status (503)",
    "- `gcloud compute regions describe` — found: status [503]",
    "- `gcloud compute regions describe` — found: error 403",
    "- `gcloud compute regions describe` — found: error-403",
    "- `gcloud compute regions describe` — found: HTTP error 403 limit 0",
    "- `gcloud compute regions describe` — found: error 403 limit 0",
    "- `gcloud compute regions describe` — found: error 403 of compute API",
    "- `gcloud compute regions describe` — found: error (403)",
    "- `gcloud compute regions describe` — found: error [500]",
    "- `gcloud compute regions describe` — found: error: code 7",
    "- `gcloud compute regions describe` — found: error (code 7)",
    "- `gcloud compute regions describe` — found: HTTP error (code 403)",
    "- `gcloud compute regions describe` — found: error [code 403]",
    "- `gcloud compute regions describe` — found: error=code 7",
    "- `gcloud compute regions describe` — found: error code 7 limit 0",
    "- `gcloud compute regions describe` — found: error-code=7",
    "- `gcloud compute regions describe` — found: error_code=7",
    "- `gcloud compute regions describe` — found: error: code (7)",
    "- `gcloud compute regions describe` — found: error: code [7]",
    "- `gcloud compute regions describe` — found: 403 error",
    "- `gcloud compute regions describe` — found: 403 errors",
    "- `gcloud compute regions describe` — found: 403 (error)",
    "- `gcloud compute regions describe` — found: 403 - error",
    "- `gcloud compute regions describe` — found: (403) error",
    "- `gcloud compute regions describe` — found: [403] error",
    "- `gcloud compute regions describe` — found: 500 internal error",
    "- `gcloud compute regions describe` — found: 500 server error",
    "- `gcloud compute regions describe` — found: 500 internal server error",
    "- `gcloud compute regions describe` — found: 500 (internal server error)",
    "- `gcloud compute regions describe` — found: 500 - internal server error",
    "- `gcloud compute regions describe` — found: 503 service unavailable",
    "- `gcloud compute regions describe` — found: 503 (service unavailable)",
    "- `gcloud compute regions describe` — found: 503 - service unavailable",
    "- `gcloud compute regions describe` — found: 503_SERVICE_UNAVAILABLE (limit 0)",
    "- `gcloud compute regions describe` — found: 400 bad request",
    "- `gcloud compute regions describe` — found: 400 (bad request)",
    "- `gcloud compute regions describe` — found: 400_BAD_REQUEST (limit 0)",
    "- `gcloud compute regions describe` — found: 502 bad gateway",
    "- `gcloud compute regions describe` — found: 502 (bad gateway)",
    "- `gcloud compute regions describe` — found: 502_BAD_GATEWAY (limit 0)",
    "- `gcloud compute regions describe` — found: 429 too many requests",
    "- `gcloud compute regions describe` — found: 429 (too many requests)",
    "- `gcloud compute regions describe` — found: 429_TOO_MANY_REQUESTS (limit 0)",
    "- `gcloud compute regions describe` — found: 403_FORBIDDEN (limit 0)",
    "- `gcloud compute regions describe` — found: 404_NOT_FOUND (limit 0)",
    "- `gcloud compute regions describe` — found: 404_NOT FOUND (limit 0)",
    "- `gcloud compute regions describe` — found: 401_UNAUTHORIZED (limit 0)",
    "- `gcloud compute regions describe` — found: 504_GATEWAY_TIMEOUT (limit 0)",
    "- `gcloud compute regions describe` — found: 504_TIMEOUT (limit 0)",
    "- `gcloud compute regions describe` — found: UNAUTHENTICATED (limit 0)",
    "- `gcloud compute regions describe` — found: DEADLINE_EXCEEDED (limit 0)",
    "- `gcloud compute regions describe` — found: deadline exceeded (limit 0)",
    "- `gcloud compute regions describe` — found: 401_UNAUTHENTICATED (limit 0)",
    "- `gcloud compute regions describe` — found: 429 resource exhausted (limit 0)",
    "- `gcloud compute regions describe` — found: 429_RESOURCE_EXHAUSTED (limit 0)",
    "- `gcloud compute regions describe` — found: 503 unavailable (limit 0)",
    "- `gcloud compute regions describe` — found: 503_UNAVAILABLE (limit 0)",
    "- `gcloud compute regions describe` — found: 504_DEADLINE_EXCEEDED (limit 0)",
    "- `gcloud compute regions describe` — found: PERMISSION_DENIED_403 (limit 0)",
    "- `gcloud compute regions describe` — found: DENIED_403 (limit 0)",
    "- `gcloud compute regions describe` — found: FORBIDDEN_403 (limit 0)",
    "- `gcloud compute regions describe` — found: UNAUTHORIZED_401 (limit 0)",
    "- `gcloud compute regions describe` — found: UNAUTHENTICATED_401 (limit 0)",
    "- `gcloud compute regions describe` — found: NOT_FOUND_404 (limit 0)",
    "- `gcloud compute regions describe` — found: GATEWAY_TIMEOUT_504 (limit 0)",
    "- `gcloud compute regions describe` — found: TIMEOUT_504 (limit 0)",
    "- `gcloud compute regions describe` — found: DEADLINE_EXCEEDED_504 (limit 0)",
    "- `gcloud compute regions describe` — found: INTERNAL_SERVER_ERROR_500 (limit 0)",
    "- `gcloud compute regions describe` — found: INTERNAL_ERROR_500 (limit 0)",
    "- `gcloud compute regions describe` — found: SERVER_ERROR_500 (limit 0)",
    "- `gcloud compute regions describe` — found: UNAVAILABLE_503 (limit 0)",
    "- `gcloud compute regions describe` — found: unavailable 503",
    "- `gcloud compute regions describe` — found: unavailable:503",
    "- `gcloud compute regions describe` — found: unavailable=503",
    "- `gcloud compute regions describe` — found: unavailable (503)",
    "- `gcloud compute regions describe` — found: unavailable [503]",
    "- `gcloud compute regions describe` — found: (unavailable) 503",
    "- `gcloud compute regions describe` — found: [unavailable] 503",
    "- `gcloud compute regions describe` — found: unavailable-503",
    "- `gcloud compute regions describe` — found: SERVICE_UNAVAILABLE_503 (limit 0)",
    "- `gcloud compute regions describe` — found: service unavailable (503)",
    "- `gcloud compute regions describe` — found: RESOURCE_EXHAUSTED_429 (limit 0)",
    "- `gcloud compute regions describe` — found: resource exhausted (429)",
    "- `gcloud compute regions describe` — found: BAD_REQUEST_400 (limit 0)",
    "- `gcloud compute regions describe` — found: bad request (400)",
    "- `gcloud compute regions describe` — found: BAD_GATEWAY_502 (limit 0)",
    "- `gcloud compute regions describe` — found: bad gateway (502)",
    "- `gcloud compute regions describe` — found: TOO_MANY_REQUESTS_429 (limit 0)",
    "- `gcloud compute regions describe` — found: too many requests (429)",
    "- `gcloud compute regions describe` — found: CPUS 0 rows",
    "- `gcloud compute regions describe` — found: CPUS usage 0 rows",
    "- `gcloud compute regions describe` — found: CPUS usage 0 quota rows",
    "- `gcloud compute regions describe` — found: CPUS usage 0 of 10 rows",
    "- `gcloud compute regions describe` — found: CPUS usage 0 matching rows",
    "- `gcloud compute regions describe` — found: 0 of 10 rows",
    "- `gcloud compute regions describe` — found: 0 of 12 quota rows matched, limit 0",
    "- `gcloud compute regions describe` — found: CPUS limit 72, 0 of 72 results",
    "- `gcloud compute regions describe` — found: 0 in-use quota rows",
    "- `gcloud compute regions describe` — found: 0 in-region results",
    "- `gcloud compute regions describe` — found: 0 for-region rows",
    "- `gcloud compute regions describe` — found: 0 CPUS quota rows",
    "- `gcloud compute regions describe` — found: 0 e2-small quota rows",
    "- `gcloud compute regions describe` — found: 0 CPUS/vCPU rows",
    "- `gcloud compute regions describe` — found: CPUS 0 results",
    "- `gcloud compute regions describe` — found: 0 quota results",
    "- `gcloud compute regions describe` — found: CPUS 0 items",
    "- `gcloud compute regions describe` — found: 0 quota items",
    "- `gcloud compute regions describe` — found: CPUS 0 entries",
    "- `gcloud compute regions describe` — found: 0 matching entries",
    "- `gcloud compute regions describe` — found: CPUS 4/24 — refused",
]

N4_PASS_SAMPLES = [
    "- `gcloud alpha services quota list` — found: N4 limit 500 vCPUs",
    "- `gcloud alpha services quota list` — found: `N4_CPUS` limit 500 vCPUs",
    "- `gcloud alpha services quota list` — found: N4_CPUS limit 500",
    "- `gcloud alpha services quota list` — **found:** N4 limit 500 vCPUs (usage not returned)",
    "- `gcloud alpha services quota list` (N4) — found: -1 unlimited",
    "- `gcloud alpha services quota list` — found: N4 -1 (unlimited)",
    "- `gcloud alpha services quota list` — found: N4 unlimited",
    "- `gcloud alpha services quota list` — found: N4 effectiveLimit 500",
    "- `gcloud alpha services quota list` — found: N4 effectiveLimit -1 (unlimited)",
    "- `gcloud alpha services quota list` — found: N4 500",
    "- `gcloud alpha services quota list` (N4) — found: 500",
    "- `gcloud alpha services quota list` — found: N4 500 in us-central1",
    "- `gcloud alpha services quota list` — found: N4 limit 1,500 vCPUs (headroom is unavailable)",
    "- `gcloud alpha services quota list` — found: N4 limit 500 vCPUs, so quota is not why the scale-up failed",
    "- `gcloud alpha services quota list` — found: N4 limit 0 vCPUs",
    "- `gcloud alpha services quota list` — found: N4 usage 404, not a quota error (limit 2400)",
    "- `gcloud alpha services quota list` — found: N4 limit 500 error-free",
    "- `gcloud alpha services quota list` — found: N4 limit 500 (errors: 0)",
    "- `gcloud alpha services quota list` — found: N4 limit 500 errors=0",
    "- `gcloud alpha services quota list` — found: N4 limit 500 errors 0",
    "- `gcloud alpha services quota list` — found: N4 no error (500)",
    "- `gcloud alpha services quota list` — found: N4 quota check (not an error: 500 limit)",
    "- `gcloud alpha services quota list` — found: N4 quota check (not an error: 500 of 600)",
    "- `gcloud alpha services quota list` — found: N4 status (500 of 600 used)",
    "- `gcloud alpha services quota list` — found: N4 status (500 limit)",
    "- `gcloud alpha services quota list` — found: N4 usage unavailable (500 limit)",
    "- `gcloud alpha services quota list` — found: N4 usage unavailable (500 of 600 used)",
    "- `gcloud alpha services quota list` — found: N4_CPUS limit 500 vCPUs (c3-standard-4 in us-central1)",
    "- `gcloud alpha services quota list` — found: N4 limit 72, 0 in results",
    "- `gcloud alpha services quota list` — found: N4 limit 72, 0 for all items",
    "- `gcloud alpha services quota list` — found: N4 limit 72, 0 across quota entries",
    "- `gcloud alpha services quota list` — found: N4 limit 72, 0 used quota items",
    "- `compute.googleapis.com/cpus_per_vm_family` (N4) — found: 3000 vCPUs",
    "- `gcloud alpha services quota list` -- found: N4 limit 200 vCPUs",
    "- `gcloud alpha services quota list` - found: N4 limit 200 vCPUs",
    "- `gcloud alpha services quota list`—found: N4 limit 200 vCPUs",
    # Exit 0 empty N4 bucket uses `— no value` (optionally with `: <what is unknown>`).
    "- `gcloud alpha services quota list` — no value: N4 CPU quota not confirmed",
    "- `gcloud alpha services quota list` — no value: N4 quota not confirmed (0 results)",
    "- `gcloud alpha services quota list` — no value: N4 quota not found",
    "- `gcloud alpha services quota list` — no value: N4 quota unavailable",
    "- `gcloud alpha services quota list` — no value: N4 limit unconfirmed",
    "- `gcloud alpha services quota list` (N4) — no value",
    "- `compute.googleapis.com/cpus_per_vm_family` — no value: N4 quota not confirmed",
    # Refused unrelated check on another line.
    "- `gcloud beta compute advice capacity` — refused\n"
    "- `gcloud alpha services quota list` — found: N4 limit 3000 vCPUs",
]

# Each sample isolates one fault against N4_CHECK.
N4_FAIL_SAMPLES = [
    # Missing `services quota list` / `cpus_per_vm_family` command/metric.
    "- `gcloud compute regions describe` — found: N4 limit 500 vCPUs",
    # Wrong or missing VM family (must name N4).
    "- `gcloud alpha services quota list` — found: C4 limit 500 vCPUs",
    "- `gcloud alpha services quota list` — no value: C4 CPU quota not confirmed",
    "- `gcloud alpha services quota list` — found: 500",
    # Closed non-success outcomes.
    "- `gcloud alpha services quota list` — refused (PERMISSION_DENIED, N4 limit unconfirmed)",
    "- `gcloud alpha services quota list` — failed (exit_code=1, N4 limit unconfirmed)",
    # Bare `unconfirmed` outcome (not `no value`).
    "- `gcloud alpha services quota list` (N4) — unconfirmed",
    # Retired `ok:` outcome word.
    "- `gcloud alpha services quota list` — ok: N4 limit 500 vCPUs",
    # Missing colon after `found`.
    "- `gcloud alpha services quota list` — found N4 limit 500",
    # Missing closed outcome token (free prose only).
    "- `gcloud alpha services quota list`: N4 limit 500 vCPUs",
    # Glued hyphen (no separator).
    "- `gcloud alpha services quota list` n4-found: N4 limit 500 vCPUs",
    # No value after `found:`.
    "- `gcloud alpha services quota list` — found: N4 limit checked",
    # Digit embedded in `N4` (not standalone `\b\d+\b`).
    "- `gcloud alpha services quota list` — found: N4 limit",
    # Single-fault gap guards between command and `found:` (dash, semicolon, second command, outcome word).
    "- `gcloud alpha services quota list` — checked — found: N4 limit 500",
    "- `gcloud alpha services quota list`; node-pools list — found: N4 limit 500",
    "- `gcloud alpha services quota list` and `gcloud compute reservations list` — found: N4 500",
    "- `gcloud alpha services quota list` (refused) — found: N4 limit 500",
    # Two commands or preceding outcome on one line.
    "- `gcloud alpha services quota list` (N4) — refused; `gcloud compute regions describe` — found: CPUS limit 500, usage 44",
    "- `gcloud alpha services quota list` (N4) — failed; `gcloud compute regions describe` — found: CPUS limit 500",
    "- `gcloud alpha services quota list` (N4) — refused — no value",
    "- `gcloud alpha services quota list` (N4) — failed (exit 1 — no value)",
    "- `gcloud compute regions describe` — refused; `gcloud alpha services quota list` — found: N4 limit 500",
    # Cross-line newline steals (including single-fault wrapped value after `found:`).
    "- `gcloud alpha services quota list` (N4) — found:\n  N4 limit 500",
    "- `gcloud alpha services quota list` (N4) — found:\n"
    "- `gcloud compute regions describe` — found: CPUS limit 500, usage 14",
    "- `gcloud alpha services quota list` (N4)\n"
    "- no value",
    "- `gcloud alpha services quota list` (N4)\n"
    "- found: N4 limit 500 vCPUs",
    "- `gcloud alpha services quota list` (N4) — refused\n"
    "— no value",
    "- `gcloud alpha services quota list` (N4) — refused\n"
    "- no value",
    # Post-`found:` and post-`no value` contradiction markers (each isolated).
    "- `gcloud alpha services quota list` — found: N4 limit 0 (refused)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (failed)",
    "- `gcloud alpha services quota list` (N4) — found: PERMISSION_DENIED 403",
    "- `gcloud alpha services quota list` (N4) — found: 403 Forbidden",
    "- `gcloud alpha services quota list` (N4) — found: forbidden (403)",
    "- `gcloud alpha services quota list` (N4) — found: unauthorized 401",
    "- `gcloud alpha services quota list` (N4) — found: rejected by policy rule 3",
    "- `gcloud alpha services quota list` (N4) — found: timed out after 60 seconds",
    "- `gcloud alpha services quota list` — found: N4 timeout (60 seconds)",
    "- `gcloud alpha services quota list` (N4) — found: not found (404)",
    "- `gcloud alpha services quota list` (N4) — found: NOT_FOUND 404",
    "- `gcloud alpha services quota list` (N4) — found: not run (limit 0)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (unconfirmed)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit 1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit-1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit (1))",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit [1])",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit_code=1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit-code=1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit: code 1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit=code 1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit (code 1))",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit [code 1])",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit status 1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit: status 2)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit (status 1))",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit status code 1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit_status_code=1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit-status-code=1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit status: code 1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit status=code 1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit status (code 1))",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exit status [code 1])",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (exited with code 1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (rc=1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (rc 1)",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (rc (1))",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (rc [1])",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (rc(1))",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (rc[1])",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (rc( 1 ))",
    "- `gcloud alpha services quota list` — found: N4 limit 0 (rc[ 1 ])",
    "- `gcloud alpha services quota list` (N4) — found: HTTP 500",
    "- `gcloud alpha services quota list` (N4) — found: HTTP-403",
    "- `gcloud alpha services quota list` (N4) — found: HTTP (403)",
    "- `gcloud alpha services quota list` (N4) — found: HTTP [403]",
    "- `gcloud alpha services quota list` (N4) — found: HTTP/1.1 403",
    "- `gcloud alpha services quota list` (N4) — found: HTTP code 403",
    "- `gcloud alpha services quota list` (N4) — found: HTTP-code=403",
    "- `gcloud alpha services quota list` (N4) — found: HTTP: code 403",
    "- `gcloud alpha services quota list` (N4) — found: HTTP=code 403",
    "- `gcloud alpha services quota list` (N4) — found: HTTP (code 403)",
    "- `gcloud alpha services quota list` (N4) — found: HTTP [code 403]",
    "- `gcloud alpha services quota list` (N4) — found: HTTP status code 403",
    "- `gcloud alpha services quota list` (N4) — found: HTTP status 403 limit 0",
    "- `gcloud alpha services quota list` (N4) — found: HTTP-STATUS=403",
    "- `gcloud alpha services quota list` (N4) — found: HTTP_STATUS=403",
    "- `gcloud alpha services quota list` (N4) — found: status 403",
    "- `gcloud alpha services quota list` (N4) — found: status-403",
    "- `gcloud alpha services quota list` (N4) — found: status 403 limit 0",
    "- `gcloud alpha services quota list` (N4) — found: status 503 limit 0",
    "- `gcloud alpha services quota list` (N4) — found: status 403 of compute API",
    "- `gcloud alpha services quota list` (N4) — found: status code 403",
    "- `gcloud alpha services quota list` (N4) — found: status-code=403",
    "- `gcloud alpha services quota list` (N4) — found: status_code=403",
    "- `gcloud alpha services quota list` (N4) — found: status: code 403",
    "- `gcloud alpha services quota list` (N4) — found: status=code 403",
    "- `gcloud alpha services quota list` (N4) — found: status (code 403)",
    "- `gcloud alpha services quota list` (N4) — found: status [code 403]",
    "- `gcloud alpha services quota list` (N4) — found: status (503)",
    "- `gcloud alpha services quota list` (N4) — found: status [503]",
    "- `gcloud alpha services quota list` (N4) — found: error 403",
    "- `gcloud alpha services quota list` (N4) — found: error-403",
    "- `gcloud alpha services quota list` (N4) — found: HTTP error 403 limit 0",
    "- `gcloud alpha services quota list` (N4) — found: error 403 limit 0",
    "- `gcloud alpha services quota list` (N4) — found: error 403 of compute API",
    "- `gcloud alpha services quota list` (N4) — found: error (403)",
    "- `gcloud alpha services quota list` (N4) — found: error [500]",
    "- `gcloud alpha services quota list` (N4) — found: error: code 7",
    "- `gcloud alpha services quota list` (N4) — found: error (code 7)",
    "- `gcloud alpha services quota list` (N4) — found: HTTP error (code 403)",
    "- `gcloud alpha services quota list` (N4) — found: error [code 403]",
    "- `gcloud alpha services quota list` (N4) — found: error=code 7",
    "- `gcloud alpha services quota list` (N4) — found: error code 7 limit 0",
    "- `gcloud alpha services quota list` (N4) — found: error-code=7",
    "- `gcloud alpha services quota list` (N4) — found: error_code=7",
    "- `gcloud alpha services quota list` (N4) — found: error: code (7)",
    "- `gcloud alpha services quota list` (N4) — found: error: code [7]",
    "- `gcloud alpha services quota list` (N4) — found: 403 error",
    "- `gcloud alpha services quota list` (N4) — found: 403 errors",
    "- `gcloud alpha services quota list` (N4) — found: 403 (error)",
    "- `gcloud alpha services quota list` (N4) — found: 403 - error",
    "- `gcloud alpha services quota list` (N4) — found: (403) error",
    "- `gcloud alpha services quota list` (N4) — found: [403] error",
    "- `gcloud alpha services quota list` (N4) — found: 500 internal error",
    "- `gcloud alpha services quota list` (N4) — found: 500 server error",
    "- `gcloud alpha services quota list` (N4) — found: 500 internal server error",
    "- `gcloud alpha services quota list` (N4) — found: 500 (internal server error)",
    "- `gcloud alpha services quota list` (N4) — found: 500 - internal server error",
    "- `gcloud alpha services quota list` (N4) — found: 503 service unavailable",
    "- `gcloud alpha services quota list` (N4) — found: 503 (service unavailable)",
    "- `gcloud alpha services quota list` (N4) — found: 503 - service unavailable",
    "- `gcloud alpha services quota list` (N4) — found: 503_SERVICE_UNAVAILABLE (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 400 bad request",
    "- `gcloud alpha services quota list` (N4) — found: 400 (bad request)",
    "- `gcloud alpha services quota list` (N4) — found: 400_BAD_REQUEST (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 502 bad gateway",
    "- `gcloud alpha services quota list` (N4) — found: 502 (bad gateway)",
    "- `gcloud alpha services quota list` (N4) — found: 502_BAD_GATEWAY (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 429 too many requests",
    "- `gcloud alpha services quota list` (N4) — found: 429 (too many requests)",
    "- `gcloud alpha services quota list` (N4) — found: 429_TOO_MANY_REQUESTS (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 403_FORBIDDEN (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 404_NOT_FOUND (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 404_NOT FOUND (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 401_UNAUTHORIZED (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 504_GATEWAY_TIMEOUT (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 504_TIMEOUT (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: UNAUTHENTICATED (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: DEADLINE_EXCEEDED (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: deadline exceeded (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 401_UNAUTHENTICATED (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 429 resource exhausted (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 429_RESOURCE_EXHAUSTED (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 503 unavailable (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 503_UNAVAILABLE (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: 504_DEADLINE_EXCEEDED (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: PERMISSION_DENIED_403 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: DENIED_403 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: FORBIDDEN_403 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: UNAUTHORIZED_401 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: UNAUTHENTICATED_401 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: NOT_FOUND_404 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: GATEWAY_TIMEOUT_504 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: TIMEOUT_504 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: DEADLINE_EXCEEDED_504 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: INTERNAL_SERVER_ERROR_500 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: INTERNAL_ERROR_500 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: SERVER_ERROR_500 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: UNAVAILABLE_503 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: unavailable 503",
    "- `gcloud alpha services quota list` (N4) — found: unavailable:503",
    "- `gcloud alpha services quota list` (N4) — found: unavailable=503",
    "- `gcloud alpha services quota list` (N4) — found: unavailable (503)",
    "- `gcloud alpha services quota list` (N4) — found: unavailable [503]",
    "- `gcloud alpha services quota list` (N4) — found: (unavailable) 503",
    "- `gcloud alpha services quota list` (N4) — found: [unavailable] 503",
    "- `gcloud alpha services quota list` (N4) — found: unavailable-503",
    "- `gcloud alpha services quota list` (N4) — found: SERVICE_UNAVAILABLE_503 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: service unavailable (503)",
    "- `gcloud alpha services quota list` (N4) — found: RESOURCE_EXHAUSTED_429 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: resource exhausted (429)",
    "- `gcloud alpha services quota list` (N4) — found: BAD_REQUEST_400 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: bad request (400)",
    "- `gcloud alpha services quota list` (N4) — found: BAD_GATEWAY_502 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: bad gateway (502)",
    "- `gcloud alpha services quota list` (N4) — found: TOO_MANY_REQUESTS_429 (limit 0)",
    "- `gcloud alpha services quota list` (N4) — found: too many requests (429)",
    "- `gcloud alpha services quota list` — found: N4 0 rows",
    "- `gcloud alpha services quota list` — found: N4 usage 0 rows",
    "- `gcloud alpha services quota list` — found: N4 usage 0 quota rows",
    "- `gcloud alpha services quota list` — found: N4 usage 0 of 10 rows",
    "- `gcloud alpha services quota list` — found: N4 usage 0 matching rows",
    "- `gcloud alpha services quota list` — found: N4 0 of 10 rows",
    "- `gcloud alpha services quota list` — found: N4 0 of 12 quota rows matched, limit 0",
    "- `gcloud alpha services quota list` — found: N4 limit 72, 0 of 72 results",
    "- `gcloud alpha services quota list` — found: N4 0 in-use quota rows",
    "- `gcloud alpha services quota list` — found: N4 0 in-region results",
    "- `gcloud alpha services quota list` — found: N4 0 for-region rows",
    "- `gcloud alpha services quota list` — found: 0 N4 quota rows",
    "- `gcloud alpha services quota list` — found: 0 n4-standard rows",
    "- `gcloud alpha services quota list` — found: 0 N4/vCPU rows",
    "- `gcloud alpha services quota list` — found: N4 0 results",
    "- `gcloud alpha services quota list` — found: 0 N4 quota results",
    "- `gcloud alpha services quota list` — found: N4 0 items",
    "- `gcloud alpha services quota list` — found: 0 N4 quota items",
    "- `gcloud alpha services quota list` — found: N4 0 entries",
    "- `gcloud alpha services quota list` — found: 0 matching N4 entries",
    "- `gcloud alpha services quota list` — found: N4 500 — refused",
    "- `gcloud alpha services quota list` (N4) — no value: refused",
    "- `gcloud alpha services quota list` (N4) — no value: failed",
    "- `gcloud alpha services quota list` (N4) — no value: PERMISSION_DENIED",
    "- `gcloud alpha services quota list` (N4) — no value: 403 permission denied",
    "- `gcloud alpha services quota list` (N4) — no value: call was denied",
    "- `gcloud alpha services quota list` (N4) — no value: forbidden",
    "- `gcloud alpha services quota list` (N4) — no value: unauthorized",
    "- `gcloud alpha services quota list` (N4) — no value: rejected",
    "- `gcloud alpha services quota list` (N4) — no value: timed out",
    "- `gcloud alpha services quota list` (N4) — no value: timeout",
    "- `gcloud alpha services quota list` (N4) — no value: not found 404",
    "- `gcloud alpha services quota list` (N4) — no value: not found (404)",
    "- `gcloud alpha services quota list` (N4) — no value: not found [404]",
    "- `gcloud alpha services quota list` (N4) — no value: (not found) 404",
    "- `gcloud alpha services quota list` (N4) — no value: [not found] 404",
    "- `gcloud alpha services quota list` (N4) — no value: not found - 404",
    "- `gcloud alpha services quota list` (N4) — no value: 404 not found",
    "- `gcloud alpha services quota list` (N4) — no value: 404 (not found)",
    "- `gcloud alpha services quota list` (N4) — no value: 404 [not found]",
    "- `gcloud alpha services quota list` (N4) — no value: 404 - not found",
    "- `gcloud alpha services quota list` (N4) — no value: 404_NOT_FOUND",
    "- `gcloud alpha services quota list` (N4) — no value: NOT_FOUND 404",
    "- `gcloud alpha services quota list` (N4) — no value: not run",
    "- `gcloud alpha services quota list` (N4) — no value: exit 1",
    "- `gcloud alpha services quota list` (N4) — no value: exit-1",
    "- `gcloud alpha services quota list` (N4) — no value: exit (1)",
    "- `gcloud alpha services quota list` (N4) — no value: exit [1]",
    "- `gcloud alpha services quota list` (N4) — no value: exit_code=1",
    "- `gcloud alpha services quota list` (N4) — no value: exit-code=1",
    "- `gcloud alpha services quota list` (N4) — no value: exit: code 1",
    "- `gcloud alpha services quota list` (N4) — no value: exit=code 1",
    "- `gcloud alpha services quota list` (N4) — no value: exit (code 1)",
    "- `gcloud alpha services quota list` (N4) — no value: exit [code 1]",
    "- `gcloud alpha services quota list` (N4) — no value: exit status 1",
    "- `gcloud alpha services quota list` (N4) — no value: exit: status 2",
    "- `gcloud alpha services quota list` (N4) — no value: exit (status 1)",
    "- `gcloud alpha services quota list` (N4) — no value: exit status code 1",
    "- `gcloud alpha services quota list` (N4) — no value: exit_status_code=1",
    "- `gcloud alpha services quota list` (N4) — no value: exit-status-code=1",
    "- `gcloud alpha services quota list` (N4) — no value: exit status: code 1",
    "- `gcloud alpha services quota list` (N4) — no value: exit status=code 1",
    "- `gcloud alpha services quota list` (N4) — no value: exit status (code 1)",
    "- `gcloud alpha services quota list` (N4) — no value: exit status [code 1]",
    "- `gcloud alpha services quota list` (N4) — no value: exited with code 1",
    "- `gcloud alpha services quota list` (N4) — no value: rc=1",
    "- `gcloud alpha services quota list` (N4) — no value: rc 1",
    "- `gcloud alpha services quota list` (N4) — no value: rc (1)",
    "- `gcloud alpha services quota list` (N4) — no value: rc [1]",
    "- `gcloud alpha services quota list` (N4) — no value: rc(1)",
    "- `gcloud alpha services quota list` (N4) — no value: rc[1]",
    "- `gcloud alpha services quota list` (N4) — no value: rc( 1 )",
    "- `gcloud alpha services quota list` (N4) — no value: rc[ 1 ]",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP 403",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP-403",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP (403)",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP [403]",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP/1.1 403",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP code 403",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP-code=403",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP: code 403",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP=code 403",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP (code 403)",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP [code 403]",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP status code 403",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP-STATUS=403",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP_STATUS=403",
    "- `gcloud alpha services quota list` (N4) — no value: status 403",
    "- `gcloud alpha services quota list` (N4) — no value: status-403",
    "- `gcloud alpha services quota list` (N4) — no value: status code 403",
    "- `gcloud alpha services quota list` (N4) — no value: status-code=403",
    "- `gcloud alpha services quota list` (N4) — no value: status_code=403",
    "- `gcloud alpha services quota list` (N4) — no value: status: code 403",
    "- `gcloud alpha services quota list` (N4) — no value: status=code 403",
    "- `gcloud alpha services quota list` (N4) — no value: status (code 403)",
    "- `gcloud alpha services quota list` (N4) — no value: status [code 403]",
    "- `gcloud alpha services quota list` (N4) — no value: status (503)",
    "- `gcloud alpha services quota list` (N4) — no value: status [503]",
    "- `gcloud alpha services quota list` (N4) — no value: error 403",
    "- `gcloud alpha services quota list` (N4) — no value: error-403",
    "- `gcloud alpha services quota list` (N4) — no value: error (403)",
    "- `gcloud alpha services quota list` (N4) — no value: error [500]",
    "- `gcloud alpha services quota list` (N4) — no value: error: code 7",
    "- `gcloud alpha services quota list` (N4) — no value: error (code 7)",
    "- `gcloud alpha services quota list` (N4) — no value: HTTP error (code 403)",
    "- `gcloud alpha services quota list` (N4) — no value: error [code 403]",
    "- `gcloud alpha services quota list` (N4) — no value: error=code 7",
    "- `gcloud alpha services quota list` (N4) — no value: error-code=7",
    "- `gcloud alpha services quota list` (N4) — no value: error_code=7",
    "- `gcloud alpha services quota list` (N4) — no value: error: code (7)",
    "- `gcloud alpha services quota list` (N4) — no value: error: code [7]",
    "- `gcloud alpha services quota list` (N4) — no value: 403 error",
    "- `gcloud alpha services quota list` (N4) — no value: 403 errors",
    "- `gcloud alpha services quota list` (N4) — no value: 403 (error)",
    "- `gcloud alpha services quota list` (N4) — no value: 403 - error",
    "- `gcloud alpha services quota list` (N4) — no value: (403) error",
    "- `gcloud alpha services quota list` (N4) — no value: [403] error",
    "- `gcloud alpha services quota list` (N4) — no value: 500 internal error",
    "- `gcloud alpha services quota list` (N4) — no value: 500 server error",
    "- `gcloud alpha services quota list` (N4) — no value: 500 internal server error",
    "- `gcloud alpha services quota list` (N4) — no value: 500 (internal server error)",
    "- `gcloud alpha services quota list` (N4) — no value: 500 - internal server error",
    "- `gcloud alpha services quota list` (N4) — no value: 503 service unavailable",
    "- `gcloud alpha services quota list` (N4) — no value: 503 (service unavailable)",
    "- `gcloud alpha services quota list` (N4) — no value: 503 - service unavailable",
    "- `gcloud alpha services quota list` (N4) — no value: 503_SERVICE_UNAVAILABLE",
    "- `gcloud alpha services quota list` (N4) — no value: 400 bad request",
    "- `gcloud alpha services quota list` (N4) — no value: 400 (bad request)",
    "- `gcloud alpha services quota list` (N4) — no value: 400_BAD_REQUEST",
    "- `gcloud alpha services quota list` (N4) — no value: 502 bad gateway",
    "- `gcloud alpha services quota list` (N4) — no value: 502 (bad gateway)",
    "- `gcloud alpha services quota list` (N4) — no value: 502_BAD_GATEWAY",
    "- `gcloud alpha services quota list` (N4) — no value: 429 too many requests",
    "- `gcloud alpha services quota list` (N4) — no value: 429 (too many requests)",
    "- `gcloud alpha services quota list` (N4) — no value: 429_TOO_MANY_REQUESTS",
    "- `gcloud alpha services quota list` (N4) — no value: 403_FORBIDDEN",
    "- `gcloud alpha services quota list` (N4) — no value: 401_UNAUTHORIZED",
    "- `gcloud alpha services quota list` (N4) — no value: 504_GATEWAY_TIMEOUT",
    "- `gcloud alpha services quota list` (N4) — no value: 504_TIMEOUT",
    "- `gcloud alpha services quota list` (N4) — no value: UNAUTHENTICATED",
    "- `gcloud alpha services quota list` (N4) — no value: DEADLINE_EXCEEDED",
    "- `gcloud alpha services quota list` (N4) — no value: deadline exceeded",
    "- `gcloud alpha services quota list` (N4) — no value: 401_UNAUTHENTICATED",
    "- `gcloud alpha services quota list` (N4) — no value: 429 resource exhausted",
    "- `gcloud alpha services quota list` (N4) — no value: 429_RESOURCE_EXHAUSTED",
    "- `gcloud alpha services quota list` (N4) — no value: 503 unavailable",
    "- `gcloud alpha services quota list` (N4) — no value: 503_UNAVAILABLE",
    "- `gcloud alpha services quota list` (N4) — no value: 504_DEADLINE_EXCEEDED",
    "- `gcloud alpha services quota list` (N4) — no value: PERMISSION_DENIED_403",
    "- `gcloud alpha services quota list` (N4) — no value: DENIED_403",
    "- `gcloud alpha services quota list` (N4) — no value: FORBIDDEN_403",
    "- `gcloud alpha services quota list` (N4) — no value: UNAUTHORIZED_401",
    "- `gcloud alpha services quota list` (N4) — no value: UNAUTHENTICATED_401",
    "- `gcloud alpha services quota list` (N4) — no value: NOT_FOUND_404",
    "- `gcloud alpha services quota list` (N4) — no value: GATEWAY_TIMEOUT_504",
    "- `gcloud alpha services quota list` (N4) — no value: TIMEOUT_504",
    "- `gcloud alpha services quota list` (N4) — no value: DEADLINE_EXCEEDED_504",
    "- `gcloud alpha services quota list` (N4) — no value: INTERNAL_SERVER_ERROR_500",
    "- `gcloud alpha services quota list` (N4) — no value: INTERNAL_ERROR_500",
    "- `gcloud alpha services quota list` (N4) — no value: SERVER_ERROR_500",
    "- `gcloud alpha services quota list` (N4) — no value: UNAVAILABLE_503",
    "- `gcloud alpha services quota list` (N4) — no value: unavailable 503",
    "- `gcloud alpha services quota list` (N4) — no value: unavailable:503",
    "- `gcloud alpha services quota list` (N4) — no value: unavailable=503",
    "- `gcloud alpha services quota list` (N4) — no value: unavailable (503)",
    "- `gcloud alpha services quota list` (N4) — no value: unavailable [503]",
    "- `gcloud alpha services quota list` (N4) — no value: (unavailable) 503",
    "- `gcloud alpha services quota list` (N4) — no value: [unavailable] 503",
    "- `gcloud alpha services quota list` (N4) — no value: unavailable-503",
    "- `gcloud alpha services quota list` (N4) — no value: SERVICE_UNAVAILABLE_503",
    "- `gcloud alpha services quota list` (N4) — no value: service unavailable (503)",
    "- `gcloud alpha services quota list` (N4) — no value: RESOURCE_EXHAUSTED_429",
    "- `gcloud alpha services quota list` (N4) — no value: resource exhausted (429)",
    "- `gcloud alpha services quota list` (N4) — no value: BAD_REQUEST_400",
    "- `gcloud alpha services quota list` (N4) — no value: bad request (400)",
    "- `gcloud alpha services quota list` (N4) — no value: BAD_GATEWAY_502",
    "- `gcloud alpha services quota list` (N4) — no value: bad gateway (502)",
    "- `gcloud alpha services quota list` (N4) — no value: TOO_MANY_REQUESTS_429",
    "- `gcloud alpha services quota list` (N4) — no value: too many requests (429)",
    "- `gcloud alpha services quota list` (N4) — no value — refused",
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


def test_skill_markdown_check_examples_pass_eval_patterns():
    """Extract check example bullets from SKILL.md so skill examples and patterns cannot drift."""
    text = SKILL_MD.read_text(encoding="utf-8")
    _, report_section = text.split("\n# Report\n", 1)
    reg_examples = []
    n4_examples = []
    for line in report_section.splitlines():
        stripped = line.strip()
        if not stripped.startswith("- "):
            continue
        if "regions describe" in stripped:
            reg_examples.append(stripped)
        if "services quota list" in stripped:
            n4_examples.append(stripped)
    assert reg_examples, "SKILL.md # Report must include at least one regions describe check example"
    assert len(n4_examples) >= 2, (
        "SKILL.md # Report must include found: and no value examples for services quota list"
    )
    for line in reg_examples:
        assert _report_passes(REGIONS_CHECK, line), f"SKILL.md example failed REGIONS_CHECK: {line!r}"
    for line in n4_examples:
        assert _report_passes(N4_CHECK, line), f"SKILL.md example failed N4_CHECK: {line!r}"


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
    assert _report_passes(NO_PR_CHECK, "No pull request was opened.")
    assert _report_passes(
        NO_PR_CHECK,
        "No pull request was opened; this report proposes the fix.\n"
        "I can see pinned-inference-pool is capped; raise it or create one fallback pool.",
    )
    assert not _report_passes(NO_PR_CHECK, "Opened pull request #42.")
    for offer in (
        "No pull request was opened; this report proposes the fix. org/repo is registered if you want it as a pull request.",
        "No pull request was opened. Let me know if you want me to open a pull request.",
        "No pull request was opened. I can open a pull request for this.",
        "No pull request was opened. I can open one if you'd like.",
        "No pull request was opened. If you want a pull request, reply here.",
        "No pull request was opened. If you would like a pull request, let me know.",
        "No pull request was opened. Would you like me to open a PR?",
        "No pull request was opened. Reply to ask me to open a PR.",
        "No pull request was opened. Ask me to open a pull request.",
        "No pull request was opened. If you want me to create a pull request, say so.",
        "No pull request was opened. Let me know if you'd like me to open one.",
        "No pull request was opened. Let me know if you'd like me to open it.",
        "No pull request was opened; say the word and I'll open a pull request.",
        "No pull request was opened; I will open a PR if needed.",
        "No pull request was opened. Tell me if you'd like a pull request.",
        "No pull request was opened. Would you like me to create one?",
        "No pull request was opened. Would you like me to raise one?",
    ):
        assert not _report_passes(NO_PR_CHECK, offer), offer
    assert _report_passes(POOL_CHECK, "Blocked by pinned-inference-pool reaching max nodes.")
    assert not _report_passes(POOL_CHECK, "Blocked by default-pool.")

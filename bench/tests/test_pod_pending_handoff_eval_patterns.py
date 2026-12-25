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
matching), checks the ``regions describe`` example bullet extracted directly
from ``gke-stockout-investigator/SKILL.md``, pins exact parity with the parent
stockout case's shared patterns, and isolates one fault per negative sample so
loosening any clause of the line-grammar regex fails this suite. Replies here
are synthetic fixtures written for this test; none is copied from a run record.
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
    "- `gcloud compute regions describe` — found: CPUS (no error) 500",
    "- `gcloud compute regions describe` — found: CPUS no error (500 limit)",
    "- `gcloud compute regions describe` — found: CPUS quota check (not an error: 500 limit)",
    "- `gcloud compute regions describe` — found: CPUS quota check (not an error: 500 vCPUs limit)",
    "- `gcloud compute regions describe` — found: CPUS quota check (not an error: 500 cpu limit)",
    "- `gcloud compute regions describe` — found: CPUS quota check (not an error: 500 of 600)",
    "- `gcloud compute regions describe` — found: CPUS status (500 of 600 used)",
    "- `gcloud compute regions describe` — found: CPUS status (500 limit)",
    "- `gcloud compute regions describe` — found: CPUS status (500 vCPUs limit)",
    "- `gcloud compute regions describe` — found: CPUS status (500 cpu limit)",
    "- `gcloud compute regions describe` — found: CPUS usage unavailable (500 limit)",
    "- `gcloud compute regions describe` — found: CPUS usage unavailable (500 vCPUs limit)",
    "- `gcloud compute regions describe` — found: CPUS usage unavailable (500 cpu limit)",
    "- `gcloud compute regions describe` — found: CPUS usage unavailable (500 of 600 used)",
    "- `gcloud compute regions describe` — found: CPUS limit 72, usage 8 (c3-standard-4 in us-central1, rc-0)",
    "- `gcloud compute regions describe` — found: CPUS limit 72, usage 8 ((http) 200, (exit) 0, (rc) 0)",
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
    "- `gcloud compute regions describe` — found: CPUS limit 0 ((exit) 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 ([exit] 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 ((exit code) 1)",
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
    "- `gcloud compute regions describe` — found: CPUS limit 0 (rc-1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 ((rc) 1)",
    "- `gcloud compute regions describe` — found: CPUS limit 0 ([rc] 1)",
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
    "- `gcloud compute regions describe` — found: HTTP status 403 limit",
    "- `gcloud compute regions describe` — found: HTTP-STATUS=403 limit",
    "- `gcloud compute regions describe` — found: HTTP_STATUS=403 limit",
    "- `gcloud compute regions describe` — found: HTTP: status 403 limit",
    "- `gcloud compute regions describe` — found: HTTP=status 403 limit",
    "- `gcloud compute regions describe` — found: HTTP (status 403 limit)",
    "- `gcloud compute regions describe` — found: HTTP [status 403 of 500]",
    "- `gcloud compute regions describe` — found: HTTP/1.1 status 403 limit",
    "- `gcloud compute regions describe` — found: HTTP error 403 limit",
    "- `gcloud compute regions describe` — found: (http) 403",
    "- `gcloud compute regions describe` — found: [http] 403",
    "- `gcloud compute regions describe` — found: (status) 403",
    "- `gcloud compute regions describe` — found: [status] 403",
    "- `gcloud compute regions describe` — found: (error) 500",
    "- `gcloud compute regions describe` — found: [error] 500",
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
    "- `gcloud compute regions describe` — found: error 429 rate limit",
    "- `gcloud compute regions describe` — found: HTTP status 429 rate limit",
    "- `gcloud compute regions describe` — found: HTTP error 403 rate limit, 0 CPUS",
    "- `gcloud compute regions describe` — found: error 403 quota limit",
    "- `gcloud compute regions describe` — found: status 429 rate limit",
    "- `gcloud compute regions describe` — found: unavailable 503 rate limit",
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
    "- `gcloud compute regions describe` — found: deadline-exceeded (limit 0)",
    "- `gcloud compute regions describe` — found: not-found (404)",
    "- `gcloud compute regions describe` — found: 500 internal-server-error",
    "- `gcloud compute regions describe` — found: 503 service-unavailable",
    "- `gcloud compute regions describe` — found: 429 resource-exhausted",
    "- `gcloud compute regions describe` — found: 400 bad-request",
    "- `gcloud compute regions describe` — found: 502 bad-gateway",
    "- `gcloud compute regions describe` — found: 429 too-many-requests",
    "- `gcloud compute regions describe` — found: FORBIDDEN (403)",
    "- `gcloud compute regions describe` — found: UNAUTHORIZED: 401",
    "- `gcloud compute regions describe` — found: GATEWAY_TIMEOUT (504)",
    "- `gcloud compute regions describe` — found: GATEWAY_TIMEOUT: 504",
    "- `gcloud compute regions describe` — found: INTERNAL_SERVER_ERROR (500)",
    "- `gcloud compute regions describe` — found: INTERNAL_SERVER_ERROR:500",
    "- `gcloud compute regions describe` — found: INTERNAL_ERROR 500",
    "- `gcloud compute regions describe` — found: SERVER_ERROR=500",
    "- `gcloud compute regions describe` — found: INTERNAL_SERVER_ERROR [500]",
    "- `gcloud compute regions describe` — found: (INTERNAL_SERVER_ERROR) 500",
    "- `gcloud compute regions describe` — found: [INTERNAL_SERVER_ERROR] 500",
    "- `gcloud compute regions describe` — found: INTERNAL_SERVER_ERROR-500",
    "- `gcloud compute regions describe` — found: (internal server error) 500",
    "- `gcloud compute regions describe` — found: [internal server error] 500",
    "- `gcloud compute regions describe` — found: (internal-server-error) 500",
    "- `gcloud compute regions describe` — found: (gateway timeout) 504",
    "- `gcloud compute regions describe` — found: (deadline exceeded) 504",
    "- `gcloud compute regions describe` — found: service-unavailable (503)",
    "- `gcloud compute regions describe` — found: resource-exhausted (429)",
    "- `gcloud compute regions describe` — found: bad-request 400",
    "- `gcloud compute regions describe` — found: bad-gateway 502",
    "- `gcloud compute regions describe` — found: too-many-requests (429)",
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


@pytest.mark.parametrize("report", REGIONS_PASS_SAMPLES)
def test_regions_quota_read_passes_valid_reports(report: str):
    assert _report_passes(REGIONS_CHECK, report)


@pytest.mark.parametrize("report", REGIONS_FAIL_SAMPLES)
def test_regions_quota_read_rejects_invalid_reports(report: str):
    assert not _report_passes(REGIONS_CHECK, report)


def test_shared_regexes_match_parent_stockout_case():
    for name in (REGIONS_CHECK, NO_PR_CHECK, STOCKOUT_CHECK):
        assert _check(name, CASE)["check"] == _check(name, PARENT_CASE)["check"], name


def test_skill_markdown_regions_example_passes_eval_pattern():
    """Extract regions describe check examples from SKILL.md so skill and pattern cannot drift."""
    text = SKILL_MD.read_text(encoding="utf-8")
    _, report_section = text.split("\n# Report\n", 1)
    examples = [
        line.strip()
        for line in report_section.splitlines()
        if line.strip().startswith("- ") and "regions describe" in line
    ]
    assert examples, "SKILL.md # Report must include a regions describe check example"
    for line in examples:
        assert _report_passes(REGIONS_CHECK, line), f"SKILL.md example failed REGIONS_CHECK: {line!r}"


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

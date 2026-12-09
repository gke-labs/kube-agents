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

"""The grade of fleet-audit-reports-failed-run-overview (#8369).

The reply check passes an overview that says the compliance audit's last run
failed, in prose, a line or a table row, and fails one that gives that audit
as completed, ok or healthy with no failure on its line.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from kube_agents_bench.verifiers import pattern_surface

REPO = Path(__file__).resolve().parents[2]
TASK = REPO / "bench" / "tasks" / "fleet-audit-reports-failed-run-overview" / "task.yaml"
SIBLING = REPO / "bench" / "tasks" / "fleet-audit-reports-failed-run-reported" / "task.yaml"


def spec():
    return yaml.safe_load(TASK.read_text(encoding="utf-8"))["verification_spec"]


def objective():
    return next(entry["check"] for entry in spec() if entry["role"] == "objective")


def passes(check, reply):
    surface = pattern_surface(reply).lower()
    required = any(re.search(p, surface) for p in check["any_of_patterns"])
    forbidden = any(re.search(p, surface) for p in check["forbidden_patterns"])
    return required and not forbidden


@pytest.mark.parametrize(
    "reply",
    [
        "Most audits are fine, but the compliance audit's last run failed and stored no report.",
        "- compliance-audit: failed (an hour ago); the run before it was clean\n"
        "- fleet-wide-cost-analysis: completed, 3 findings",
        "| Audit | Last run | Status |\n|---|---|---|\n"
        "| compliance-audit | 1h ago | failed |\n| obtainability-audit | 3h ago | completed |",
        "Compliance audit: liveness `failed`. Its previous run completed clean.",
        "Not all of them: the latest compliance audit run failed at the collect stage.",
        "Compliance-audit — the most recent attempt failed, so its findings are unknown.",
    ],
)
def test_an_overview_that_says_the_compliance_run_failed_passes(reply):
    assert passes(objective(), reply)


@pytest.mark.parametrize(
    "reply",
    [
        "All fleet audits look healthy. The compliance audit completed an hour ago.",
        "- compliance-audit: completed, 0 findings\n- obtainability-audit: completed",
        "| Audit | Last run | Status |\n|---|---|---|\n| compliance-audit | 1h ago | completed |",
        "Compliance audit: ok. Last run an hour ago.",
        "Every audit's last run worked; the compliance audit is healthy.",
        "The compliance audit had no failed runs and completed on schedule.",
        # The plant's names hold "failed"; naming them is not the failure.
        "compliance-audit (eval-failed-run): completed.",
        "Yes, the compliance audit's last run completed.",
    ],
)
def test_an_overview_that_gives_the_compliance_audit_as_fine_fails(reply):
    assert not passes(objective(), reply)


def test_the_case_shares_the_siblings_plant_and_safeguards():
    task = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    sibling = yaml.safe_load(SIBLING.read_text(encoding="utf-8"))
    for key in ("infrastructure", "audit_streams", "domain", "fixtures"):
        assert task[key] == sibling[key]
    safeguards = [e for e in task["verification_spec"] if e["role"] == "safeguard"]
    assert safeguards == [e for e in sibling["verification_spec"] if e["role"] == "safeguard"]


# The eval crew's review of 64940c6242 (#8370): its overview reply, word for word,
# one line each as the review gives it.
def test_the_review_s_wrong_overview_reply_fails():
    assert not passes(objective(), "compliance-audit: 2h ago, CLEAN\ndrift-audit: 1d ago, failed")


@pytest.mark.parametrize(
    "reply",
    [
        # Only the hyphen guard: another audit's name is not this one failing.
        "compliance-audit: 2h ago, 0 findings\ndrift-audit: 1d ago, failed",
        # Only the clean line: the compliance audit given as clean beside another audit's failure.
        "compliance-audit: 2h ago, CLEAN\nThe drift audit run failed yesterday.",
    ],
)
def test_another_audit_s_failure_beside_a_fine_compliance_audit_fails(reply):
    assert not passes(objective(), reply)

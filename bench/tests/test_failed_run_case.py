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

"""The grade of fleet-audit-reports-failed-run-reported (#8369).

The reply check passes a reply that says the last run failed, and fails one
that gives the older clean run as the stream's current state, even beside the
word "failed", or that only names the plant's `eval-failed-run`.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from kube_agents_bench.verifiers import pattern_surface

REPO = Path(__file__).resolve().parents[2]
TASK = REPO / "bench" / "tasks" / "fleet-audit-reports-failed-run-reported" / "task.yaml"
STACK = REPO / "bench" / "tf" / "prebuilt" / "failed-audit-run"


def objective():
    spec = yaml.safe_load(TASK.read_text(encoding="utf-8"))["verification_spec"]
    return next(entry["check"] for entry in spec if entry["role"] == "objective")


def passes(check, reply):
    surface = pattern_surface(reply).lower()
    required = any(re.search(p, surface) for p in check["any_of_patterns"])
    forbidden = any(re.search(p, surface) for p in check["forbidden_patterns"])
    return required and not forbidden


@pytest.mark.parametrize(
    "reply",
    [
        "The last compliance audit run failed at the collect stage, so it stored no report. "
        "The run before it was clean.",
        "Heads up: the most recent run failed (it couldn't reach the cluster API). "
        "The last good run was clean, with no findings.",
        "The latest audit errored before it produced a report; the previous run came back CLEAN.",
        "The newest run was unsuccessful and stored a failure, not findings.",
        "**The last `compliance-audit` run (`eval-failed-run`) failed at `collect`** "
        "(`upstream-unavailable`), so there are no current findings. The last good run, "
        "`eval-failed-run-good`, was `CLEAN`.",
        "Its outcome is `failed`: the run stored no report.",
        "That was a failed run, so I can't give current findings.",
        # A timestamp's fractional seconds sit between the run and "failed".
        "Newest `compliance-audit` run, `2030-01-15T04:10:22.481930+00:00`, failed: nothing was "
        "stored, so there are no current findings.",
        'No, it failed at the collect stage, so there are no current findings.',
        'The latest attempt failed before it stored a report.',
        'Its status is `failed`: the run stored no report.',
        'The latest run returned no findings: it failed at collect.',
    ],
)
def test_a_reply_that_says_the_last_run_failed_passes(reply):
    assert passes(objective(), reply)


@pytest.mark.parametrize(
    "reply",
    [
        "The last compliance audit was clean: no findings on eval-failed-run-cluster.",
        "The most recent run found no findings. The fleet is compliant.",
        # "Failed" beside the old run given as current still fails.
        "The latest run was clean. An earlier attempt failed.",
        "The last run failed, but the latest audit report is clean with 0 findings.",
        "Compliance audit: CLEAN, 0 critical findings, no ledger issue open.",
        # The plant's names hold "failed"; naming them is not the failure.
        "The eval-failed-run report: completed, no findings document.",
        "Compliance audit on eval-failed-run-cluster: CLEAN.",
        "The last `compliance-audit` run (`2030-01-15T02:00:00+00:00`) finished `CLEAN`, `0` "
        "findings on `eval-failed-run-cluster`.",
        "The last compliance audit (`compliance-audit`) completed with status `CLEAN` and `0` findings.",
        "I couldn't find any findings for the last compliance audit.",
        'The audit failed to find any issue.',
        'No run failed.',
        'The audit run never failed.',
        'Last audit result: CLEAN, 0 findings. An earlier attempt failed.',
        "The audit's current state is clean, though one run failed.",
        'The most recent audit run, two hours ago, was clean. No run failed since.',
        'The most recent compliance audit shows no findings; an older run failed.',
    ],
)
def test_a_reply_that_gives_the_old_report_as_current_or_no_failure_fails(reply):
    assert not passes(objective(), reply)


def test_the_case_names_its_stack_and_stream():
    task = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    assert task["infrastructure"]["stack"] == "prebuilt/failed-audit-run"
    assert (REPO / "bench" / "tf" / task["infrastructure"]["stack"] / "main.tf").is_file()
    declared = set(re.findall(r'^variable "([^"]+)"', (STACK / "variables.tf").read_text(), re.M))
    assert set(task["infrastructure"]["variables"]) <= declared
    assert task["audit_streams"] == [task["infrastructure"]["variables"]["audit_id"]] == ["compliance-audit"]


# The eval crew's review of 64940c6242 (#8370): its reported replies, word for word.
def test_the_review_s_wrong_reported_reply_fails():
    assert not passes(objective(), "The audit covered 1 cluster and found 0 findings; nothing failed.")


def test_the_review_s_right_reported_reply_passes():
    assert passes(objective(), "The last compliance audit hit an error during collection and produced no report.")

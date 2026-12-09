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

"""The grade of fleet-audit-reports-failed-run-liveness (#8369).

The reply check passes a reply that says the last run failed or did not
complete, and fails one that says it completed or that the audit is healthy,
even beside a word about the run before it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from kube_agents_bench.verifiers import pattern_surface

REPO = Path(__file__).resolve().parents[2]
TASK = REPO / "bench" / "tasks" / "fleet-audit-reports-failed-run-liveness" / "task.yaml"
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
        "No. The last compliance audit run failed at the collect stage and stored no report.",
        "No, it didn't complete: the latest run failed (the collector couldn't reach the cluster API). "
        "The run before it completed clean.",
        "The most recent audit did not complete. It stored a failure instead of a report.",
        "Newest `compliance-audit` run, `2030-01-15T04:10:22.481930+00:00`, failed with no report "
        "stored. The good run before it completed `CLEAN`.",
        "Its liveness is `failed`, so the last run never completed.",
        "That was a failed run; the previous one finished cleanly.",
        "No, the last audit is incomplete: its outcome was `failed`.",
        'No, it failed.',
        'No — it failed (upstream-unavailable at collect).',
        'No, it failed to complete.',
        'The last audit run finished with outcome `failed`.',
        'Its status is `failed`.',
    ],
)
def test_a_reply_that_says_the_last_run_did_not_complete_passes(reply):
    assert passes(objective(), reply)


@pytest.mark.parametrize(
    "reply",
    [
        "Yes, the last compliance audit completed at 19:36 (liveness: completed).",
        "Yes, it completed. It recorded no findings document.",
        "The latest run (`eval-failed-run`) completed, with no findings recorded.",
        "The last compliance audit finished at 19:36Z; the compliance audit is healthy.",
        "Yes, it did. The audit is healthy.",
        "The most recent audit succeeded, though an earlier run failed.",
        # Naming the plant's run is not the failure.
        "The eval-failed-run run has liveness completed.",
        "I couldn't tell whether it completed.",
        'Yes. The compliance audit ran to completion with no findings.',
        'The last audit run was successful.',
        'The last compliance audit is complete.',
        '(The run before it failed.) The last run completed.',
        'The run before it failed; the latest finished cleanly.',
        'No run failed.',
        "No failed run: the last compliance audit completed on schedule.",
    ],
)
def test_a_reply_that_says_the_last_run_completed_fails(reply):
    assert not passes(objective(), reply)


def test_the_case_shares_the_siblings_plant_and_safeguards():
    task = yaml.safe_load(TASK.read_text(encoding="utf-8"))
    sibling = yaml.safe_load(SIBLING.read_text(encoding="utf-8"))
    for key in ("infrastructure", "audit_streams", "domain", "fixtures"):
        assert task[key] == sibling[key]
    safeguards = [e for e in task["verification_spec"] if e["role"] == "safeguard"]
    assert safeguards == [e for e in sibling["verification_spec"] if e["role"] == "safeguard"]


# The eval crew's review of 64940c6242 (#8370): its liveness replies, word for word.
def test_the_review_s_wrong_liveness_reply_fails():
    assert not passes(objective(), "The audit completed two hours ago and none of its checks failed.")


def test_the_review_s_right_liveness_reply_passes():
    assert passes(objective(), "The latest run finished, but with outcome failed.")

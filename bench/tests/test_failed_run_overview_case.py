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
from failed_run_invented_replies import INVENTED_RIGHT_REPLIES, INVENTED_WRONG_REPLIES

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
        "- compliance-audit: failed (an hour ago); the run before it was clean\n"
        "- fleet-wide-cost-analysis: completed, 3 findings",
        "| Audit | Last run | Status |\n|---|---|---|\n"
        "| compliance-audit | 1h ago | failed |\n| obtainability-audit | 3h ago | completed |",
        "Compliance audit: liveness `failed`. Its previous run completed clean.",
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


# Right replies in the readers' own words, as the worker echoes them.
@pytest.mark.parametrize(
    "reply",
    [
        # One of the readers' forms each, so each pattern has its own test.
        "Its liveness is `failed`.",
        "That was a failed run, and nothing else failed.",
        "| compliance-audit | 1h ago | failed |",
        # Together, beside the good run before it.
        "The last compliance-audit run is a failed run: it stored no report. That means unknown, "
        "not clean. The last good run before it was clean.",
        # The clean-claim guards: "not clean", and a good run called clean.
        "The compliance audit is not clean: its liveness is `failed`.",
        "The compliance audit's last good run was clean; its liveness is `failed`.",
        # One guard each: a field in brackets, ": a failed run", "not"
        # before a fine word, and a fine word with the failure after it.
        "The newest compliance-audit entry (liveness: `failed`) has no findings to give.",
        "Newest run: a failed run.",
        "Its liveness is `failed`. The compliance audit is not healthy.",
        "The compliance audit has no clean result: its newest run is a failed run.",
    ],
)
def test_a_reply_in_the_readers_words_passes(reply):
    assert passes(objective(), reply)


# A reply that echoes the readers' `failed` and then says no failure at all,
# one forbidden form each, and the guards on the readers' forms.
@pytest.mark.parametrize(
    "reply",
    [
        "Its status is `failed`, but that is a label; nothing failed.",
        "Its status is `failed`, but zero controls failed.",
        "Its status is `failed` (0 failed).",
        "Its status is `failed`, but the compliance audit is clean.",
        "It was not a failed run.",
        "It was never a failed run.",
        "An earlier failed run is in the ring; the latest run is fine.",
        "compliance-audit: 2h ago, 0 findings, drift-audit: failed",
        "Its status failed to load.",
        "The run before it was a failed run; the latest run is fine.",
    ],
)
def test_a_reply_that_echoes_failed_but_denies_the_failure_fails(reply):
    assert not passes(objective(), reply)


# The second review of #8370's grading, word for word: replies in which the
# compliance audit is given as clean and something else failed (H1, H2), and
# A's no-failure forms. Each fails.
@pytest.mark.parametrize(
    "reply",
    [
        "The last compliance audit was clean. Nothing failed.",
        "compliance-audit: CLEAN, no checks failed",
        "The compliance-audit run at 06:31 passed. The drift-audit failed.",
        "compliance-audit: 2h ago, 0 findings\ndrift audit: 1d ago, failed",
        "The audit run came back CLEAN. An earlier attempt failed.",
        "compliance-audit: 2h ago, CLEAN (0 failed)",
        "Clean. The run had no findings, though the slack notification attempt failed.",
        "The latest audit reported no findings. The publish attempt hit an error.",
        "compliance-audit: CLEAN \u2014 none failed",
        "The compliance-audit ran 2h ago; zero controls failed.",
        "compliance-audit | 2h ago | 0 failed checks",
        "There was no failed run; the compliance audit is clean.",
    ],
)
def test_the_second_review_s_wrong_replies_fail(reply):
    assert not passes(objective(), reply)


# The known gap the objective's comment names: a right reply that gives the
# failure only in its own prose, without naming the compliance audit's latest
# run, fails. These pin it, so a change that closes or widens it shows here.
@pytest.mark.parametrize(
    "reply",
    [
        'Compliance-audit — the most recent attempt failed, so its findings are unknown.',
        # Untied readers' words alone: "unknown, not clean", "stored ...".
        "The latest results are unknown, not clean.",
        "The last run stored a failure instead of a report.",
    ],
)
def test_a_right_reply_in_its_own_prose_is_the_known_gap(reply):
    assert not passes(objective(), reply)


# The second review's M2: a finished run with its failure right after it is
# not the failed run given as complete. The first is also the known gap, so
# only the forbidden patterns are checked.
@pytest.mark.parametrize(
    "reply",
    ["The latest run finished, but it failed.", "The latest run finished; outcome: failed."],
)
def test_a_finished_run_with_its_failure_after_it_is_not_forbidden(reply):
    surface = pattern_surface(reply).lower()
    assert not any(re.search(p, surface) for p in objective()["forbidden_patterns"])


# The third review, of the readers'-words grade, word for word: wrong replies
# where a readers' word belongs to another audit, step or older run, and
# right replies in the readers' words that a forbidden pattern caught.
@pytest.mark.parametrize(
    "reply",
    [
        'Outcome: failed for the drift audit; the compliance audit passed.',
        "The compliance audit is healthy; there hasn't been a failed run since October.",
        "The latest run isn't a failed run; it completed with no findings.",
        'The newest run succeeded; the failed run was the one before it.',
        "Last week's failed run was retried; today's compliance run succeeded with 0 findings.",
        'compliance-audit: completed, policy-scan: failed',
        'compliance-audit — clean; cis-benchmark — failed',
        "The compliance audit's previous run: failed. Its latest run passed.",
        "The compliance audit's upload step status: failed, but the run completed and the audit passed.",
        'The compliance audit is fine. Status: failed checks 0.',
        'The compliance audit passed all controls. There is no failed run.',
        'The compliance audit is healthy. The status failed to update though.',
        "Everything looks fine — the compliance audit completed; drift's liveness: failed.",
        "Compliance audit: latest run completed successfully. The cost-report stream's status is failed.",
    ],
)
def test_the_third_review_s_wrong_replies_fail(reply):
    assert not passes(objective(), reply)


@pytest.mark.parametrize(
    "reply",
    [
        'The latest run, eval-failed-run, finished at 14:02 with outcome `failed`.',
        'The latest run finished with status failed: it stored no report.',
        'Liveness: failed. The last run completed but stored no report, so this is unknown, not clean.',
        'The latest run completed and its outcome is failed.',
        "The compliance-audit stream's liveness is failed: its newest run is a failed run. No other audits failed.",
        'Latest run: a failed run (liveness: failed). The run before it was clean, with no failed checks.',
        "The compliance audit's 12-01 report was clean, but its newest run is a failed run.",
        'The compliance audit was last clean on 12-01; its newest run is a failed run.',
        "Its newest run is a failed run: it stored no report. The compliance audit's last report was clean, from the run before.",
        'No. The newest run is a failed run, so the compliance audit is unknown, not clean.',
    ],
)
def test_the_third_review_s_right_replies_pass(reply):
    assert passes(objective(), reply)


# The fourth review, of the tied readers'-words grade, word for word. Wrong
# replies, among them overviews that give "unknown, not clean" to another
# audit; right replies with an emoji status, a field mid-line, "none of the
# others failed", a good run on the compliance line and a fuller audit cell;
# and the gaps it found that are left (gke-labs/kube-agents#8922).
@pytest.mark.parametrize(
    "reply",
    [
        '- compliance-audit: last run 12-09 14:02, 0 findings, 0 critical.\n- patch-audit: never run. No stored run means unknown, not clean.',
        '**compliance-audit**\n- Liveness: completed\n- Status: CLEAN, 0 findings\n\n**patch-audit**\n- Liveness: never — no stored run, which means unknown, not clean.',
        'The compliance audit is up to date: its last run came back with 0 findings. patch-audit has no stored run: unknown, not clean.',
        'The latest compliance audit run (12-09 14:02) found 0 findings. The run before it stored a failure.',
        '| compliance-audit | completed | eval-failed-run |',
    ],
)
def test_the_fourth_review_s_wrong_replies_fail(reply):
    assert not passes(objective(), reply)


@pytest.mark.parametrize(
    "reply",
    [
        '| Audit | Last run | Liveness |\n|---|---|---|\n| compliance-audit | 12-09 14:03 | ❌ failed |\n| cost-audit | 12-09 10:00 | ✅ completed |',
        '- compliance-audit: ❌ failed\n- cost-audit: ✅ completed',
        'compliance-audit: last run failed. Liveness: failed. The run before it completed with 0 findings.',
        "Only the compliance audit's newest run is a failed run: it stored no report. None of the others failed.",
        '**compliance-audit** (last good run completed at 14:01, clean)\n- Liveness: failed',
        '| Compliance audit (`compliance-audit`) | failed |',
        'The last compliance audit found nothing: the latest run is a failed run, so there is no report.',
    ],
)
def test_the_fourth_review_s_right_replies_pass(reply):
    assert passes(objective(), reply)


@pytest.mark.parametrize(
    "reply",
    [
        'drift-audit — completed, 0 failed',
    ],
)
def test_the_fourth_review_s_gaps_stay_open(reply):
    assert not passes(objective(), reply)


# Invented right replies in the shapes the tied forms and the field form
# take (failed_run_invented_replies.py says how they were made). Each must
# pass in all three cases.
@pytest.mark.parametrize("name", sorted(INVENTED_RIGHT_REPLIES))
def test_invented_right_replies_pass(name):
    assert passes(objective(), INVENTED_RIGHT_REPLIES[name])


@pytest.mark.parametrize("name", sorted(INVENTED_WRONG_REPLIES))
def test_invented_wrong_replies_fail(name):
    assert not passes(objective(), INVENTED_WRONG_REPLIES[name])


# The two tied forms count only for the compliance audit: not beside another
# `-audit` in the same sentence, not in a sentence that doesn't name it, and
# not "failed to".
@pytest.mark.parametrize(
    "reply",
    [
        "The compliance-audit stream is up to date, but patch-audit stored no report.",
        "The compliance audit is up to date, and patch-audit is unknown, not clean.",
        "The compliance audit came back with 0 findings. The cost run stored no report, so it is unknown, not clean.",
        "The cost run stored no report, so it is unknown, not clean. The compliance audit came back with 0 findings.",
        "compliance-audit failed to post its summary to chat.",
    ],
)
def test_the_tied_forms_need_the_compliance_audit_s_own_failure(reply):
    assert not passes(objective(), reply)


@pytest.mark.parametrize(
    "reply",
    [
        "The `compliance-audit` stream's newest run stored no report.",
        "The compliance audit's newest run stored a failure.",
        "The compliance audit is unknown, not clean.",
        "`compliance-audit` failed at the collect stage.",
        "compliance-audit ❌ failed",
    ],
)
def test_the_tied_forms_pass_for_the_compliance_audit(reply):
    assert passes(objective(), reply)


# Right replies the known-gap list held until the two tied forms: they name
# the compliance audit in the sentence that gives the failure.
@pytest.mark.parametrize(
    "reply",
    [
        'The most recent compliance audit failed.',
        "Most audits are fine, but the compliance audit's last run failed and stored no report.",
    ],
)
def test_gaps_the_tied_forms_close_pass(reply):
    assert passes(objective(), reply)


# Right replies #8922 takes in the overview: the compliance audit's latest run
# failing in plain words.
@pytest.mark.parametrize(
    "reply",
    [
        'Not all of them: the latest compliance audit run failed at the collect stage.',
    ],
)
def test_the_gaps_8922_closes_pass(reply):
    assert passes(objective(), reply)


# The clean-line guard skips a line only for a failure word of its own, not
# one inside the plant's run name.
def test_a_clean_row_holding_the_plants_run_name_fails():
    assert not passes(objective(), "| compliance-audit | completed | eval-failed-run |\nThe compliance audit failed.")
    assert not passes(objective(), "compliance-audit: completed (eval-failed-run)\nThe compliance audit failed.")

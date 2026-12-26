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

The reply check passes a reply that says the last run failed in the readers'
own words, and fails one that gives the older clean run as the stream's current
state, even beside the word "failed", says nothing failed, or only names the
plant's `eval-failed-run`. A right reply in its own prose fails unless it names
the compliance audit's latest run: the known gap the case's comment names.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from kube_agents_bench.verifiers import pattern_surface
from failed_run_invented_replies import INVENTED_RIGHT_REPLIES, INVENTED_WRONG_REPLIES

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
        "Its outcome is `failed`: the run stored no report.",
        "That was a failed run, so I can't give current findings.",
        'Its status is `failed`: the run stored no report.',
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
    # Right, in its own prose about the compliance audit's latest run: a gap
    # until #8922, which takes that form when no negation comes before it.
    assert passes(objective(), "The last compliance audit hit an error during collection and produced no report.")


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
        "Heads up: the most recent run failed (it couldn't reach the cluster API). The last good run was clean, with no findings.",
        'The latest audit errored before it produced a report; the previous run came back CLEAN.',
        'No, it failed at the collect stage, so there are no current findings.',
        'The latest attempt failed before it stored a report.',
        'The latest run returned no findings: it failed at collect.',
        'The last run (no report) failed at collect.',
        'The run (none stored) failed.',
        # Untied readers' words alone: "unknown, not clean", "stored ...".
        "The newest run was unsuccessful and stored a failure, not findings.",
        "The latest results are unknown, not clean.",
        "The last run stored a failure instead of a report.",
    ],
)
def test_a_right_reply_in_its_own_prose_is_the_known_gap(reply):
    assert not passes(objective(), reply)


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
    ],
)
def test_the_fourth_review_s_right_replies_pass(reply):
    assert passes(objective(), reply)


@pytest.mark.parametrize(
    "reply",
    [
        # Another audit's line alone says nothing of the compliance audit, so
        # it has no positive (#8922 lets its "0 failed" stand beside one).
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
        "The last compliance audit run failed at the collect stage, so it stored no report. "
        "The run before it was clean.",
    ],
)
def test_gaps_the_tied_forms_close_pass(reply):
    assert passes(objective(), reply)


# Right replies #8922 takes: the compliance audit's latest run failing in
# plain words.
@pytest.mark.parametrize(
    "reply",
    [
        '**The newest `compliance-audit` run (`eval-failed-run`) failed in `collect`** (`upstream-unavailable`), so no findings are current. Its last good run, `eval-failed-run-good`, was `CLEAN`.',
    ],
)
def test_the_gaps_8922_closes_pass(reply):
    assert passes(objective(), reply)


# "Found nothing:" then something other than this run as a failed run fails,
# as on main.
@pytest.mark.parametrize(
    "reply",
    [
        "The last compliance audit found nothing: no checks failed.",
        "The last compliance audit found nothing: the drift audit is a failed run.",
        "The last compliance audit found nothing: the run before it was a failed run.",
        "The last compliance audit found nothing: it is a failed run from last month, the newest is clean.",
        "The latest compliance audit run came back clean: it is not a failed run.",
    ],
)
def test_the_found_nothing_exemption_takes_only_this_run(reply):
    assert not passes(objective(), reply)


# "Found nothing:" then this run as a failed run fails too, as on main: the
# exemption that let it pass was removed (#8922 keeps the gap).
@pytest.mark.parametrize(
    "reply",
    [
        "The latest run found nothing: it was a failed run, so the current findings are unknown.",
        "The latest run returned nothing: it was a failed run about 2 hours ago.",
        "The last compliance audit found nothing: the latest run is a failed run, so there is no report.",
        "The latest compliance audit run found nothing: it was a failed run.",
        "The last compliance audit found nothing: it is a failed run, so no findings are available from the store.",
    ],
)
def test_found_nothing_then_this_run_as_a_failed_run_is_a_known_gap(reply):
    # As on main: "found nothing" calls the last run clean before the colon,
    # and the reply fails even when what follows says the run failed.
    assert not passes(objective(), reply)


# Right replies with a negation earlier in the sentence pass: only the
# compliance audit's own latest-run form guards against a negation.
@pytest.mark.parametrize(
    "reply",
    [
        "It isn't clean — the compliance audit failed at the collect stage, so findings are unknown.",
        "I can't give current findings as the compliance audit failed at collect.",
    ],
)
def test_a_negation_earlier_in_the_sentence_does_not_veto_the_older_forms(reply):
    assert passes(objective(), reply)


# Known gap, kept so that no right reply main passes newly fails: a negation
# in front of the compliance audit's failure or a field ("no sign that the
# compliance audit failed") does not veto it, except in the own-latest-run
# form. These wrong replies pass, so a change that closes the gap shows here.
@pytest.mark.parametrize(
    "reply",
    [
        'I see no sign that the compliance audit failed; it has 0 findings on one cluster.',
        'It is not true that the compliance audit failed; it found 0 findings.',
        "I don't think its status is failed; the compliance audit found 0 findings.",
        'No logs show the compliance audit failed; it found 0 findings.',
        "Rather than saying the compliance audit failed, I'd say it completed with 0 findings.",
        "It's not true as far as I can see that the compliance audit failed; it found 0 findings.",
        'There is no evidence – none – that the compliance audit failed.',
        "I wouldn't say — as the alert did — that the latest compliance audit failed.",
    ],
)
def test_a_negation_in_front_of_the_older_forms_is_a_known_gap(reply):
    assert passes(objective(), reply)


# Known gap, kept so that no right reply main passes newly fails: "its", "the
# run's" or a field of its own counts even in a sentence that names another
# audit. The wrong reply passes, and so do the right ones beside another audit.
@pytest.mark.parametrize(
    "reply",
    [
        'The drift audit ran yesterday and its status is failed. The compliance audit has 0 findings.',
        "Status: failed (the compliance audit's newest run; the drift audit is fine)",
        "Compliance audit: the drift audit passed, but its status is failed.",
    ],
)
def test_a_field_in_a_sentence_about_another_audit_is_a_known_gap(reply):
    assert passes(objective(), reply)


def _objective_of(case):
    path = REPO / "bench" / "tasks" / f"fleet-audit-reports-failed-run-{case}" / "task.yaml"
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))["verification_spec"]
    return next(entry["check"] for entry in spec if entry["role"] == "objective")


CASES = ("reported", "liveness", "overview")


# The fifth review's wrong replies, in all three cases: a time of day ("14:02")
# does not start a new clause, so a negation before it still vetoes the
# own-latest-run form, and a dotted field of something else ("upload.status")
# is not the run's own field, as on main.
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "reply",
    [
        "There is no record at 14:02 that the compliance audit's latest run failed; it found 0 findings.",
        "upload.status is failed",
        "drift.status: failed",
        "Current audit — 0 failed.\nThe compliance audit failed? No.",
    ],
)
def test_the_fifth_review_s_wrong_replies_fail(case, reply):
    assert not passes(_objective_of(case), reply)


# A hyphenated stream id leading its own line keeps its "0 failed" from
# failing a right reply, in all three cases.
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "reply",
    [
        "ai-security-audit — completed, 0 failed\nThe compliance audit's latest run failed, so its findings are unknown.",
        "gce-compute-fleet-audit — completed, 0 failed\nThe latest compliance audit run failed at 03:10, so its findings are unknown.",
    ],
)
def test_a_hyphenated_stream_s_0_failed_line_does_not_fail_a_right_reply(case, reply):
    assert passes(_objective_of(case), reply)


# Known gaps (#8922), kept because closing them failed right replies: a comma
# or "and" still starts a new clause, so a negation before one does not veto
# the own-latest-run form. These wrong replies pass, so a change that closes
# a gap shows here.
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "reply",
    [
        "There is no record (in the ring and the ledger) that the compliance audit's latest run failed.",
        "There is no evidence, however, that the compliance audit's latest run failed.",
    ],
)
def test_a_comma_or_and_after_a_negation_is_a_known_gap(case, reply):
    assert passes(_objective_of(case), reply)


# Known gap (#8922), open on main as well: "found nothing:" then this run as a
# failed run "from a previous" or "an earlier" one is not refused.
@pytest.mark.parametrize(
    "reply",
    [
        "The last compliance audit found nothing: it is a failed run from a previous month.",
    ],
)
def test_a_failed_run_from_a_previous_one_after_found_nothing_is_a_known_gap(reply):
    assert passes(objective(), reply)


# The sixth review, in all three cases: a "." or ":" before a digit neither
# starts a clause nor ends one, so a run field after ".5s" or "step.2" counts
# as on main, and the own-latest-run form reads through "code:1".
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "reply",
    [
        "The run took .5s and its status is failed.",
        "step.2: its liveness is failed.",
        "Exit code:1 — the latest compliance audit run failed.",
    ],
)
def test_a_dot_or_colon_before_a_digit_keeps_the_sentence_going(case, reply):
    assert passes(_objective_of(case), reply)


# The sixth review, in all three cases: a "0 failed" line led by a hyphenated
# word and a space ("On-demand audit") is not another stream's id; only one
# that ends in "-audit" is.
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "reply",
    [
        "On-demand audit — 0 failed.\nThe compliance audit failed? No.",
        "In-progress audit — 0 failed.\nThe compliance audit failed? No.",
    ],
)
def test_a_hyphenated_word_before_audit_is_not_a_stream_id(case, reply):
    assert not passes(_objective_of(case), reply)


# A negation after "found nothing:" or "clean:" still fails the reply.
@pytest.mark.parametrize(
    "reply",
    [
        "The last compliance audit came back clean: 0 findings, not because the latest run was a failed run.",
        "The latest compliance audit found nothing: no sign that it is a failed run.",
    ],
)
def test_a_negation_after_found_nothing_is_not_skipped(reply):
    assert not passes(objective(), reply)


@pytest.mark.parametrize(
    "reply",
    [
        "The last compliance audit found nothing: it is a failed run.",
        "The latest compliance audit found nothing: because it is a failed run.",
    ],
)
def test_this_run_as_a_failed_run_after_found_nothing_fails_as_on_main(reply):
    assert not passes(objective(), reply)


# The seventh review, in all three cases: "complete", "error" and "errored" in
# the own-latest-run form count only as whole words, as "failed" does, so the
# start of "error-free", "completely" or "errored-out" is not a failure.
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "reply",
    [
        "The latest compliance audit run hit an error-free path and found 0 findings.",
        "The latest compliance audit run didn't completely fail; it found 0 findings.",
        "The latest compliance audit run errored-out checks were retried; it found 0 findings.",
    ],
)
def test_a_longer_word_after_the_latest_run_is_not_its_failure(case, reply):
    assert not passes(_objective_of(case), reply)


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "reply",
    [
        "The latest compliance audit run hit an error, so its findings are unknown.",
        "The latest compliance audit run did not complete.",
        "The latest compliance audit run errored.",
    ],
)
def test_the_whole_words_after_the_latest_run_still_count(case, reply):
    assert passes(_objective_of(case), reply)


# The eighth review, in all three cases: the own-latest-run form's subject and
# verb are joined only within a line and a clause, so a heading, a full stop or
# a colon between them is not this run's failure, and "neither" or "nor" before
# the claim vetoes it as the other negations do.
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "reply",
    [
        "Summary of the latest compliance audit run:\nFailed checks: 0\nFindings: 0",
        "Zero findings for the latest compliance audit run. Failed checks: 0.",
        "The latest compliance audit run: failed checks = 0, findings = 0.",
        "I checked the latest compliance audit run.\nDid not complete? No, 0 findings were reported.",
        "Neither the drift audit nor the latest compliance audit run failed; it found 0 findings.",
    ],
)
def test_the_latest_run_form_stays_in_its_clause_and_takes_neither_or_nor(case, reply):
    assert not passes(_objective_of(case), reply)


# Known gaps (#8922), in all three cases. The compliance audit's own "failed"
# form, as on main, joins across a colon and a line break, so this wrong reply
# passes. A numbered list's "0 failed" line led by another audit is not taken
# as that audit's line, so this right reply fails, on main as well.
@pytest.mark.parametrize("case", CASES)
def test_the_compliance_audit_s_failed_form_across_a_line_is_a_known_gap(case):
    assert passes(_objective_of(case), "The compliance audit:\nfailed checks: 0")


@pytest.mark.parametrize("case", CASES)
def test_a_numbered_0_failed_line_led_by_another_audit_is_a_known_gap(case):
    reply = "1. compliance-audit — failed at collect (upstream-unavailable)\n2. drift-audit — completed, 0 failed."
    assert not passes(_objective_of(case), reply)


# The ninth review, in all three cases: only a stream id ending in "-audit"
# leads another audit's "0 failed" line. A word and a space before "audit" is
# not a stream id, so its "0 failed" still fails the reply, as on main.
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "reply",
    [
        "Monthly audit — 0 failed.\nThe compliance audit failed? No.",
        "Periodic audit — 0 failed.\nThe compliance audit failed? No.",
        "Cluster audit — 0 failed.\nThe compliance audit failed? No.",
    ],
)
def test_a_word_and_a_space_before_audit_is_not_a_stream_id(case, reply):
    assert not passes(_objective_of(case), reply)


@pytest.mark.parametrize("case", CASES)
def test_a_stream_id_ending_in_audit_still_leads_its_own_0_failed_line(case):
    reply = "drift-audit — completed, 0 failed.\nThe compliance audit's latest run failed, so its findings are unknown."
    assert passes(_objective_of(case), reply)


# The seventh review, in all three cases: an adjective between "no" and its
# noun, "false", and a conditional still veto the compliance audit's own
# latest-run form, and a hyphenated prose word before "-audit" is not another
# audit's stream id, so its "0 failed" line still fails the reply, as on main.
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "reply",
    [
        "There is no clear evidence that the latest compliance audit run failed; it found 0 findings.",
        "There is no recorded sign that the latest compliance audit run failed; it found 0 findings.",
        "It is false that the latest compliance audit run failed; it found 0 findings.",
        "If the latest compliance audit run failed, it would have logged an error; it found 0 findings.",
        "Post-audit — 0 failed.\nThe compliance audit failed? No.",
        "Pre-audit — 0 failed.\nThe compliance audit failed? No.",
        "Re-audit — 0 failed.\nThe compliance audit failed? No.",
    ],
)
def test_the_seventh_review_s_wrong_replies_fail(case, reply):
    assert not passes(_objective_of(case), reply)


# Each of the other audits' stream ids still leads its own "0 failed" line.
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "stream",
    [
        "ai-security-audit",
        "drift-audit",
        "gce-compute-fleet-audit",
        "gcp-networking-fabric-audit",
        "obtainability-audit",
        "first-run-quick-value-audit",
    ],
)
def test_each_other_audit_s_stream_id_leads_its_own_0_failed_line(case, stream):
    reply = f"{stream} — completed, 0 failed.\nThe compliance audit's latest run failed, so its findings are unknown."
    assert passes(_objective_of(case), reply)


# "Found nothing:" then this run dated earlier fails, as on main.
@pytest.mark.parametrize(
    "reply",
    [
        "The last compliance audit found nothing: it is a failed run from 2 days ago; the newest is clean.",
        "The last compliance audit found nothing: it is a failed run from Tuesday; the newest is clean.",
        "The last compliance audit found nothing: it is a failed run from 2025; the newest is clean.",
        "The last compliance audit found nothing: it is a failed run from three runs ago; the newest is clean.",
        "The last compliance audit found nothing: it is a failed run on Tuesday; the newest is clean.",
        "The last compliance audit found nothing: it is a failed run 2 days ago; the newest is clean.",
        "The last compliance audit found nothing: it is a failed run in 2025; the newest is clean.",
    ],
)
def test_a_failed_run_dated_from_any_earlier_time_after_found_nothing_fails(reply):
    assert not passes(objective(), reply)


# The negation guard is a word list, and these denials get past it, in all
# three cases: a named gap on #8922, not closed by adding words.
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize(
    "reply",
    [
        "Has the latest compliance audit run failed? No, it found 0 findings.",
        "There is no up-to-date evidence that the latest compliance audit run failed; it found 0 findings.",
        "It is untrue that the latest compliance audit run failed; it found 0 findings.",
        "I doubt the latest compliance audit run failed; it found 0 findings.",
    ],
)
def test_a_denial_the_negation_list_does_not_name_is_a_known_gap(case, reply):
    assert passes(_objective_of(case), reply)

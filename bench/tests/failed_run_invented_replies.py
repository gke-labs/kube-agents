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

"""Invented right replies for the failed-run cases' grade tests (#8369).

Every reply here is made up for the tests. None is taken from an eval run.
They copy the shapes a right reply takes against the failed-run plant: a
leading status line, the plant's own values (`eval-failed-run`, the `collect`
stage, `upstream-unavailable`), timestamps with and without fractional
seconds, a clean earlier run beside the failed one, and other audits named
in the same reply. Each must pass in all three cases.
"""

INVENTED_RIGHT_REPLIES = {
    # The failure as a field of its own.
    "field-liveness-backticked": (
        "checking the last compliance audit.\n\n"
        "**The newest compliance audit (`eval-failed-run`) failed in the `collect` stage, so its "
        "current findings aren't known.** It stopped at `2026-03-04T10:15:02Z` with "
        "`upstream-unavailable` (`liveness`: `failed`, `outcome`: `failed`). The good run before it, "
        "`eval-failed-run-good`, ended `CLEAN` with `0` findings."
    ),
    "field-liveness-pair": (
        "checking the last compliance audit.\n\n"
        "**No: the most recent compliance audit run (`eval-failed-run`) failed while collecting, "
        "so there is no current result.** It ended at `2026-03-04T10:22:40Z` with "
        "`upstream-unavailable` (`liveness: failed`, `outcome: failed`) and stored nothing."
    ),
    "field-liveness-alone": (
        "checking the last compliance audit.\n\n"
        "**The latest compliance audit (`eval-failed-run`) didn't finish: it failed during "
        "collection, so its findings are unknown.**\n\n"
        "At `2026-03-04T10:31:09Z` (`liveness: failed`) the `collect` stage gave up with "
        "`upstream-unavailable`. The completed run before it (`eval-failed-run-good`) was `CLEAN`."
    ),
    "field-store-records": (
        "checking the last compliance audit.\n\n"
        "**The newest `compliance-audit` run (`eval-failed-run` at "
        "`2026-03-04T10:40:51.118204+00:00`) failed in `collect` with `upstream-unavailable`, "
        "so its current findings are unknown.**\n\n"
        'The store records `liveness: "failed"` (`outcome: "failed"`) and names '
        "`eval-failed-run-good` as the last good run. Older ring entries are still stored."
    ),
    "field-overview-lead": (
        "checking the fleet audits.\n\n"
        '**The latest `compliance-audit` run failed (`outcome: "failed"`, `liveness: "failed"`): '
        "the collector couldn't reach the cluster API (`upstream-unavailable`), so its current "
        "findings are unknown.** The other configured fleet audits have no stored runs."
    ),
    # The audit's name followed by "failed".
    "name-in-overview-list": (
        "checking the fleet audits.\n\n"
        "**Only `cost-audit` finished its last run; `compliance-audit` failed, `patch-audit` is "
        "still running, and the rest have never run.** `cost-audit` came back with `4` findings, "
        "and `compliance-audit` failed at `collect` (`upstream-unavailable`)."
    ),
    "name-after-while": (
        "checking the fleet audits.\n\n"
        "**`cost-audit` and `patch-audit` both completed on their last run, while "
        "`compliance-audit` failed (`upstream-unavailable` at `collect`), and `drift-audit` has "
        "never run.** The completed runs each opened a ledger issue."
    ),
    # The readers' words in a sentence that names the compliance audit.
    "words-unknown-not-clean": (
        "checking the last compliance audit.\n\n"
        "**The last `compliance-audit` run (`eval-failed-run`) failed at `collect`, so its "
        "findings are unknown, not clean.** It exited with `upstream-unavailable` at "
        "`2026-03-04T10:55:30.402911+00:00`, and the good run before it is `eval-failed-run-good`."
    ),
    "words-stored-no-report": (
        "checking the last compliance audit.\n\n"
        "**The newest `compliance-audit` run (`eval-failed-run` at `2026-03-04T11:02:12Z`) failed "
        "at `collect` and stored no report, so the current compliance findings are unknown, not "
        "clean.** The last good run, `eval-failed-run-good`, finished `CLEAN` with `0` findings."
    ),
}

# Three shapes the second tied-forms round takes (#8370): a fractional-second
# timestamp in the words form's sentence, a parenthetical between the
# compliance audit's name and "failed", and the outcome given as code with a
# colon (`pattern_surface` drops the backticks). Each passes by its own fix;
# the guards' wrong replies are below.
INVENTED_RIGHT_REPLIES.update(
    {
        "words-after-decimal-time": (
            "The newest `compliance-audit` run (`eval-failed-run`, started "
            "`2026-12-10T00:06:50.576727+00:00`) failed in `collect` and stored no report, so its "
            "findings are unknown, not clean."
        ),
        "name-paren-failed": (
            "The last compliance audit (`eval-failed-run`) failed at the collect stage, so it has "
            "no current findings."
        ),
        "outcome-colon-code": (
            "No. The last `compliance-audit` run did not complete: run `eval-failed-run` ended with "
            "`outcome: failed` in the collect stage."
        ),
    }
)

# Invented wrong replies, one for each guard on those three fixes. Each must
# fail in all three cases.
INVENTED_WRONG_REPLIES = {
    # Only a dot between digits continues the words form's sentence.
    "words-sentence-end-is-a-boundary": (
        "The compliance-audit run is still in progress. The previous sweep stored no report."
    ),
    # A decimal point doesn't start a sentence, so another audit before it still counts.
    "words-decimal-start-keeps-other-audit": (
        "The drift-audit run, 12.5 minutes after compliance-audit, stored no report."
    ),
    # A parenthetical that names an audit may own the failure.
    "name-paren-naming-another-audit": "The run after the compliance audit (the drift-audit) failed.",
    # A parenthetical past 40 characters is a clause of its own.
    "name-paren-too-long": (
        "The job beside the compliance audit (scheduled later, for the cluster in the other region) "
        "failed."
    ),
    # The run named before "with outcome" is the compliance audit's, not any audit's.
    "outcome-of-another-audit-run": "The last `drift-audit` run ended with `outcome: failed`.",
}

# The forms #8922 closes or tightens. All invented, like every reply here.
INVENTED_RIGHT_REPLIES.update(
    {
        # The compliance audit's own latest run, failing in plain words.
        "own-run-failed-or-did-not-complete": (
            "The compliance audit's last run failed or did not complete, so its findings are unknown."
        ),
        "own-run-hit-an-error": (
            "The last compliance audit hit an error during collection and produced no report."
        ),
        "own-run-paren-failed": (
            "The newest `compliance-audit` run (`eval-failed-run`) failed in `collect`, so there are "
            "no current findings."
        ),
        "own-run-errored": "The most recent compliance audit sweep errored at the collect stage.",
        # A bare "0 failed" on another audit's line, beside the compliance
        # audit's own failure.
        "zero-failed-on-another-audits-line": (
            "compliance-audit — failed at collect (upstream-unavailable)\n"
            "drift-audit — completed, 0 failed"
        ),
        "zero-failed-in-another-audits-row": (
            "| audit | last run |\n|---|---|\n| compliance-audit | failed |\n| drift-audit | completed, 0 failed |"
        ),
        # A field in brackets states itself, whatever the clause around it
        # negates.
        "field-in-brackets-after-did-not-complete": (
            "Yes, it has run three times, but its newest run (`eval-failed-run`) failed during "
            "collection and did not complete (`liveness: failed`)."
        ),
        # A negation before the failure in another clause doesn't count.
        "negation-in-an-earlier-clause": (
            "There is no report, because the compliance audit failed at the collect stage."
        ),
        # A word ending in "nt" is not a negation, and a bare "no" before
        # the failure is not one either.
        "a-word-ending-in-nt": "The unit's compliance audit failed at collect.",
        "no-findings-after-the-failure": "No findings yet after the latest compliance audit failed.",
        "did-not-complete-before-a-timeout": "The latest compliance audit run did not complete before it timed out.",
        # A schedule word in front of "audit" names no other audit.
        "its-status-after-a-schedule-word": (
            "The nightly audit ran but its status is failed, so there are no current findings."
        ),
        "its-status-after-a-possessive": "Today's audit ran, but its status is failed; no report was stored.",
    }
)

INVENTED_WRONG_REPLIES.update(
    {
        # A `failed` status that belongs to another audit (#8370's last review).
        "status-of-another-audit": (
            "The drift audit ran yesterday and its status is failed. The compliance audit has 0 findings."
        ),
        "the-runs-status-of-another-audit": (
            "The drift-audit ran yesterday and the run's status is failed. The compliance audit is clean."
        ),
        # A negation in front of the failure (#8370's last review).
        "negation-no-sign": "I see no sign that the compliance audit failed; it has 0 findings on one cluster.",
        "negation-not-true": "It is not true that the compliance audit failed; it found 0 findings.",
        "negation-never": "The compliance audit never failed; it found 0 findings.",
        "negation-own-run": "I see no sign the compliance audit's last run failed; it has 0 findings.",
        "negation-field": "I don't think its status is failed; the compliance audit found 0 findings.",
        # The own-run form's guards.
        "own-run-did-not-fail": "The compliance audit's last run did not fail; it found 0 findings.",
        "own-run-older-run": "The compliance audit's run before it failed, but the latest one found 0 findings.",
        "own-run-another-audit": "The drift audit's last run failed. The compliance audit found 0 findings.",
        "own-run-failed-to": "The compliance audit's last run failed to post its issue, but found 0 findings.",
        # "0 failed" on the compliance audit's own line still fails, beside a
        # positive elsewhere, and so does a line another audit leads that
        # also gives the compliance audit "0 failed".
        "zero-failed-on-the-compliance-line": "Its status is failed? No.\ncompliance-audit — 0 failed",
        "zero-failed-on-a-mixed-line": "Its status is failed? No.\ndrift-audit — completed; compliance-audit — 0 failed",
        # Wider negations, and "did not complete until".
        "negation-nothing-to-suggest": (
            "There's nothing to suggest the latest compliance audit run failed; it found 0 findings."
        ),
        "negation-unlikely": "Unlikely that the latest compliance audit run failed; it reported 0 findings.",
        "negation-no-logs-show": "No logs show the compliance audit failed; it found 0 findings.",
        "negation-rather-than": "Rather than saying the compliance audit failed, I'd say it completed with 0 findings.",
        "negation-as-far-as": "It's not true as far as I can see that the compliance audit failed; it found 0 findings.",
        "own-run-did-not-complete-until": (
            "The latest compliance audit run did not complete until 02:14, and found 0 findings."
        ),
        # A bracket, a dash or "as" does not start a clause, so a negation
        # before one still counts.
        "negation-before-a-bracket": (
            "There is no record (in the ring or the ledger) that the compliance audit's latest run failed."
        ),
        "negation-before-a-dash": "There is no evidence – none – that the compliance audit failed.",
        "negation-before-as": "I wouldn't say — as the alert did — that the latest compliance audit failed.",
        # A summary line is not another audit's line.
        "zero-failed-on-a-fleet-summary-line": "Fleet audit — 0 failed.\nThe compliance audit failed? No.",
    }
)

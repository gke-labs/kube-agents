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

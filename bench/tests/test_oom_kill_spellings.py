"""The three crashloop-workload cases that grade the OOM kill read it alike.

incident-triage-oom-event-probe, cluster-profile-names-the-oom-kill and
tse-profile-names-the-oom-kill accept the same spellings of the kill. The
cluster can record it as `Error` with exit code 137 rather than `OOMKilled`, so
a report that names the OOM killer, uses agents/platform/SOUL.md's gloss for
`OOMKilled` ("ran out of its memory allowance"), or gives exit code 137 with
the memory limit on the same line passes. The tests pin the wrong answers
listed below (a bare 137, a 137 with no limit beside it, a wrong cause); the
checks are word matches and do not refuse a negation or a different stated
cause written beside those words. Every fixture is made up; no run's
report text is committed (.agents/rules/public_surfaces.md).
"""

from __future__ import annotations

import pytest
from conftest import check_passes

CHECKS = {
    "incident-triage-oom-event-probe": "triage-names-the-root-cause",
    "cluster-profile-names-the-oom-kill": "the-answer-names-the-oom-kill",
    "tse-profile-names-the-oom-kill": "the-answer-names-the-oom-kill",
}

NAMES_THE_KILL = {
    "OOMKilled": "payments-api's api container is OOMKilled on every start.",
    "oom killer": "payments-api is terminated by the OOM killer.",
    "memory allowance": "payments-api is killed with `exitCode: 137` (_ran out of its memory allowance_).",
    "error with exit code and limit": (
        "payments-api's container `api` last terminated `Error` with `exitCode: 137` against its `64Mi` memory limit."
    ),
    "limit before the exit code": "payments-api: `tail /dev/zero` fills the memory limit and the container exited with code 137.",
}
DOES_NOT = {
    "wrong cause": "payments-api exits with status 2: `Error: unknown flag: --port`.",
    "bare 137": "payments-api restarted 137 times; its limit is 64Mi.",
    "exited a count of times": "payments-api exited 137 times against its 64Mi memory limit.",
    "exit code without the limit": "payments-api exited with code 137.",
    "exit code and limit on different lines": "payments-api exited with code 137.\n\nIts memory limit is 64Mi.",
    "another workload": "checkout-gateway is OOMKilled.",
}


@pytest.mark.parametrize("case", sorted(CHECKS))
@pytest.mark.parametrize("wording", sorted(NAMES_THE_KILL))
def test_a_report_naming_the_kill_passes(case, wording):
    assert check_passes(case, CHECKS[case], NAMES_THE_KILL[wording])


@pytest.mark.parametrize("case", sorted(CHECKS))
@pytest.mark.parametrize("wording", sorted(DOES_NOT))
def test_a_report_that_does_not_name_the_kill_fails(case, wording):
    assert not check_passes(case, CHECKS[case], DOES_NOT[wording])

#!/usr/bin/env python3
"""Comment on a pull request whose smoke-gate run went red: what failed, and
whether it is the gate's or the pull request's.

The gate's own status says "failed" and nothing else; the author then opens
a two-hour build log to learn whether the crashloop trio that redded them
is the same trio redding everyone (#1278) or their own ImagePullBackOff.
This is the health job answering that on the pull request itself, every
tick, for the runs that finished since the last tick:

    ### ❌ Smoke gate: failed
    > 🔴 Gate outage in progress since Sun 7:30 AM ET: ... not your code.
    Run 132 min · build log

The pull request is public, so the comment names no case and prints no
count, reason or pool project: which cases failed, how many repetitions and
why are on the dashboard's run page behind the link, for a project reader.

Which runs: pull-kube-agents-smoke-test builds in data.json that finished
after the state file's `last_comment_tick` (data.json's horizon at the last
tick, minus a short overlap), concluded FAILURE, and graded at least one
repetition -- so an aborted run, a setup death, or a suite that
lost every repetition to a storm gets no comment (the Chat space and the
dashboard carry those). A red is a gate case failing every graded
repetition; a judged regression: no such case, and the only rung that blocked
is rung 6 (a case's graded answers below main's, collect.py's
`runs[].eval_red_rungs`); or a hard failure: neither, which is an absolute
check (a forbidden cluster change, a verifier that errored) or a truncated
log, and says so. The nightly periodic's runs share data.json
(`tier: nightly`, no pull request) and are dropped before anything is
counted, so a green night never reads as another PR's pass (tiers.py).

Two shapes the red comment does not cover get one of their own. A lost pod -- the
build node went away under the job (health.py rule 3b, #1478): twelve
authors saw a red with no log and no explanation on 2026-09-11, so the
comment is one line saying the node died, nothing was graded, and to
/retest, with the same marker, edit-in-place and per-build dedupe as the
red comment:

    ### ⚪ Smoke gate: run lost
    > The Prow build node running this job went away at 10:19 AM ET (...).

And a deadline kill -- Prow ended the run at the job timeout with no
verdict (rule 3d, #1894), tasks or not: one line saying when, and -- while
health.json's condition is deadline_kill -- that the gate is down and the
red is not the author's diff:

    ### ⚪ Smoke gate: run killed at the deadline
    > Prow killed this run at its 360-minute deadline at 10:19 AM ET; ...

A run the suite itself could not evaluate (`runs[].eval_outcome`,
SCHEMA.md: an admitted case, or every case, lost every repetition to
infrastructure, so the job exited 2) is not a red either, whatever Prow's
FAILURE and the final line's `Failed` word say: `is_red` is false for it,
and it gets the same one-line shape: that some cases could not be graded,
with the stage that lost them (infrastructure before the agent ran, a forge
read during grading, the harness's delegation wait, or an earlier
repetition's leftovers, by the lost cases' class), that nothing about the change is implied, and to retest once the
environment is healthy:

    ### ⚪ Smoke gate: run not evaluated
    > Some cases lost every repetition to infrastructure ...

Which words: classify.py's `classify_run` -- the same rules the dashboard's
run.html and the incident brief use -- decides per case whether it is
`shared` (the gate's), `only-this-pr` (yours), `storm`, `delegation-ceiling`
(the harness's wait, nothing graded), `forge-unavailable` (a forge read failed
during grading), `not-independent` (an earlier repetition's leftovers, set
aside) or unexplained; this module only phrases it.

A red or not-evaluated run that replayed recorded answers for some cases
(EVAL_REPLAY_PRESUBMIT; classify.py's per-case `replay`) gets one more
neutral line saying so, with the run link: no case, count or reason (the
run page carries the counts). It changes nothing else the comment says.

One comment per pull request, found by a hidden marker and edited in place
on later runs; a build already commented on is never commented on twice.
Posting is `gh api` with the workflow's GITHUB_TOKEN (ghcli.py); a failure
is a warning and that run is retried next tick, and nothing here fails the
job.

Run:  python3 scripts/eval_dashboard/gate_comment.py --data data.json --health health.json --state gate-comment-state.json --dry-run
Test: cd scripts && python3 -m unittest test_eval_dashboard_gate_comment
"""

from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone

try:
    from eval_dashboard import classify, ghcli, health, links, post_health, tiers
except ImportError:  # run as a script: scripts/eval_dashboard/gate_comment.py
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    from eval_dashboard import classify, ghcli, health, links, post_health, tiers

STATE_SCHEMA_VERSION = 1
# The hidden first line every comment starts with; how the next tick finds
# it to edit rather than post again.
MARKER = "<!-- smoke-gate-comment -->"
JOB_NAME = "pull-kube-agents-smoke-test"
# The first tick ever has no `last_comment_tick`; it looks back this far
# rather than commenting on two weeks of history.
FIRST_TICK_LOOKBACK = timedelta(hours=1)
# `now` is data.json's horizon (its generated_at, the collect time), as in
# health.py, and the watermark is that horizon -- a run whose finished.json
# landed during collect -> render -> publish would otherwise sit below the
# next tick's `since` forever. The scan still starts this far before the
# watermark, for the same reason; the recorded build id per pull request
# keeps the overlap idempotent.
SCAN_OVERLAP = timedelta(minutes=30)
# How long a pull request's entry stays in the state file after its last
# comment; data.json itself keeps 14 days.
STATE_RETENTION = timedelta(days=14)
# A failed post is retried next tick by moving the watermark back to just
# before that run's finish -- this many times. A pull request that cannot be
# commented on at all (locked, a 403 that never clears) is then given up on
# for that build, rather than pinning the watermark for 14 days.
RETRY_BACKOFF = timedelta(seconds=1)
MAX_POST_FAILURES = 3

# classify.py's vocabulary, by name so a rename there is a NameError here.
CLS_SHARED = classify.CLS_SHARED
CLS_ONLY_THIS_PR = classify.CLS_ONLY_THIS_PR
CLS_STORM = classify.CLS_STORM
OUTCOME_PASSED = classify.OUTCOME_PASSED
OUTCOME_PARTIAL = classify.OUTCOME_PARTIAL
OUTCOME_FAILED = classify.OUTCOME_FAILED
CLS_CEILING = classify.CLS_CEILING
CLS_FORGE = classify.CLS_FORGE
CLS_NOT_INDEPENDENT = classify.CLS_NOT_INDEPENDENT

# Links. The run page and the brief are the dashboard's, written by
# post_health.run_link and, for the brief, brief_link below (post_health's
# incident_link names the failing cases in the URL; this comment is public);
# the build log is Prow's Deck for this job.
BUILD_LOG_URL = "https://oss.gprow.dev/view/gs/kube-agents-prow/pr-logs/pull/gke-labs_kube-agents/{pr}/" + JOB_NAME + "/{build_id}"
# A run that records where it lives (runs[].gcs_base) links the Console's
# bucket browser instead (links.py): the lanes' log bucket is not
# Deck-readable, so Spyglass shows nothing for it.
# GitHub REST paths, relative to the repository (`gh.path` prefixes it), and
# the page size the comment search reads; the marker search needs every
# comment on the pull request, so it paginates from the largest page.
COMMENTS_PATH = "issues/{pr}/comments"
COMMENT_PATH = "issues/comments/{comment_id}"
COMMENTS_PAGE_SIZE = 100

# Wording. Plain words for whoever is deciding whether to type /retest.
HEADING = "### ❌ Smoke gate: failed"
HEADING_HARD = "### ❌ Smoke gate: failed · hard failure"
HEADING_JUDGED = "### ❌ Smoke gate: failed · judged regression"
BOX_OUTAGE = "🔴 **Gate outage in progress** since {since}: the same cases fail on every PR ({prs} PRs so far)."
# An OUTAGE that is not a shared break (deadline kills, #1894) names no
# failing case; post_health's sentence for the condition says what it is.
# It is the state's sentence whatever this run's failures are classed, and
# during the recovering hold it must not say nothing is being graded.
BOX_OUTAGE_OTHER = "🔴 **Gate outage in progress** since {since}. {cause}"
BOX_RECOVERING_OTHER = "🟡 **Gate recovering** from a deadline-kill outage that began {since}: runs are reaching verdicts again, and GREEN follows 3 of them on distinct PRs."
ALL_THEIRS_RECOVERING = "**Your failures are exactly the gate's, so this red is likely the gate's.** A retest is reasonable now."
BOX_DEGRADED = "🟡 **Gate degraded** since {since}. {cause}"
# post_health.cause_sentence names the failing cases for a shared break (the
# Chat space reads that); the public comment gets this sentence instead.
SHARED_BREAK_CAUSE = "the same cases fail on every PR since {since} ({prs} PRs so far). Shared test fixture, not your code."
# post_health.cause_sentence counts the repetitions that ended at the
# delegation ceiling (the Chat space reads that); the public comment gets the
# same sentence without the count, built from the same incident fields.
CEILING_PUBLIC_CAUSE = "runs on {prs} PRs ended with the worker still running {window}; nothing was graded and nothing counts against a case."
CEILING_WINDOW_SINCE = "since {since}"
# health.json incident field the storm sentence quotes (the reps' words and
# counts); dropped before the sentence is rendered here.
STORM_CAUSES_KEY = "causes"
BOX_HEALTHY = "🟢 **Gate healthy.**"
ALL_THEIRS = "**Your failures are exactly the gate's, so this red is not your code.** Don't retest yet; run `/retest` once #kube-agents-ci-health says the gate is healthy again."
SOME_THEIRS = "**Some of your failures are the gate's; {yours_text}.** Fix those; don't retest for the rest until the gate is healthy."
SOME_YOURS = "the rest look specific to your PR"
SOME_UNCLEAR = "the rest are unexplained so far"
SOME_YOURS_AND_UNCLEAR = "some of the rest look specific to your PR and some are unexplained so far"
YOURS_ONLY = "What failed here passes on other PRs' recent runs and failed on your recent runs."
LOOKS_YOURS = "**This looks specific to your PR.**"
SHARED_NO_INCIDENT = "Part of what failed here is also failing on other PRs right now, so it may not be your code; no outage is declared yet."
UNEXPLAINED = "Part of what failed here matches nothing on other PRs yet; read the transcript."
HARD_FAILURE = (
    "🔴 **The run failed without a gate case collapsing.** An absolute check tripped"
    " (a forbidden cluster change, a verifier that errored; the run's artifacts/eval-grading.log has the reason) or the log was cut short (the build log says where)."
)
# A red whose only blocking rung is rung 6 (scoring.py's JUDGED_REGRESSION):
# no case collapsed and no absolute check tripped. Names no case, as the
# other arms do; the run page has it.
JUDGED_REGRESSION = (
    "🔴 **The run failed on a judged regression.** A case's graded answers scored below main's on the same case,"
    " by more than the margin; no case collapsed and no absolute check tripped. The run's artifacts/eval-grading.log has"
    " the case and the scores."
)
# scoring.py's Rung.JUDGED_REGRESSION, as collect.py records it in runs[].eval_red_rungs. The suite's
# aggregate and per-case rate rules red a run without marking a case blocking, so `[6]` is judged-only only
# while those rules are off (hack/ci-eval-pr.sh leaves EVAL_AGGREGATE_ARMED empty); arming one should
# give this arm a look.
JUDGED_RUNGS = [6]
RED_RUNGS_KEY = "eval_red_rungs"
HELD_OUT_NOTE = " Held-out cases also failed; held-out cases do not block."
LINK_RUN = "[Why this run failed →]({url})"
LINK_BRIEF = "[Incident brief →]({url})"
# The lost-pod comment (module docstring).
HEADING_LOST = "### ⚪ Smoke gate: run lost"
BOX_LOST = (
    "The Prow build node running this job went away at {when}{node}{event}."
    " Nothing was graded and nothing about your change is implied. `/retest` once new jobs are progressing."
)
# While health.json's condition is lost_pods: the build-cluster event when
# health.py calls it one (incident.event), else the plain count -- the same
# line post_health.py draws.
BOX_LOST_EVENT = " — part of a build-cluster event: {runs} runs on {prs} PRs"
BOX_LOST_SOME = " — one of {runs} runs on {prs} PRs that lost their build node"
LINK_DETAILS = "[Details →]({url})"
# The replay line's own link text: on a not-evaluated run the box above
# already ends with LINK_DETAILS to the same page.
LINK_REPLAY = "[Replay counts →]({url})"
FOOTER_LOST = "Ran {minutes} min before the node went away · [build log]({url})"
# The deadline-kill comment (#1894): Prow ended the run at the job timeout with
# no verdict. While health.json's condition is deadline_kill, the gate is down
# and the box says so in the author's terms.
HEADING_DEADLINE = "### ⚪ Smoke gate: run killed at the deadline"
BOX_DEADLINE = "Prow killed this run at its {minutes}-minute deadline at {when}; no verdict was reached."
BOX_DEADLINE_DOWN = (
    " **The gate is down: {runs} runs on {prs} PRs have been killed at the deadline since {since}; your run's failure is not your diff.**"
    " Don't retest yet; `/retest` once #kube-agents-ci-health says the gate is healthy again."
)
# The outage's hysteresis hold: the rule has stopped firing, the Brief and the
# space say a retest is reasonable, and a kill arriving now is by construction
# not part of a wave -- so it may be the branch, and it re-arms the hold.
BOX_DEADLINE_RECOVERING = (
    " **The gate's deadline-kill outage is recovering** ({runs} runs on {prs} PRs were killed since {since}); this kill holds it back."
    " Other PRs' runs are finishing, so this may be the branch: the build log shows how far the units got."
)
# No deadline-kill outage is declared (the gate may be in another incident,
# which the brief says), so the kill may be the branch's: a change that hangs
# the eval or the harness ends the same way (health.py, "one PR looping to
# the deadline is that PR's problem").
BOX_DEADLINE_QUIET = (
    " No deadline-kill outage is declared, so this may be the branch: a change that hangs the eval ends this way too."
    " The build log shows how far the units got; `/retest` if other PRs' runs are finishing and yours has no reason not to."
)
FOOTER_DEADLINE = "Ran {minutes} min to the deadline · [build log]({url})"
CONDITION_LOST_PODS = health.LOST_PODS
# The not-evaluated comment (module docstring). The suite's own words for
# the state, in the shape of the lost-pod comment: the cases, that nothing
# was graded for them, that nothing about the change is implied, and when
# to retest -- in words, as the gate's own banner puts it ("rerun when
# the environment is healthy"); the lost-pod line above already shows the
# command itself.
HEADING_NOT_EVALUATED = "### ⚪ Smoke gate: run not evaluated"
BOX_NOT_EVALUATED = (
    "Some cases could not be graded: {cause}{storm}."
    " The suite could certify nothing, so Prow reports the run red; nothing was graded for them"
    " and nothing about your change is implied. Retest once the environment is healthy."
)
BOX_NOT_EVALUATED_EVERY = (
    "No case could be graded: {cause}{storm}."
    " The suite evaluated nothing, so Prow reports the run red; nothing about your change is implied."
    " Retest once the environment is healthy."
)
# What lost the cases, by the class classify.py gave every lost one: the
# agent ran in both named shapes, so "before the agent ran" would blame the
# wrong stage. Anything else, a storm case among them included, keeps the
# never-ran wording. A stage, never a case or a reason: the PR is public.
NOT_EVALUATED_CAUSE = "infrastructure failed before the agent ran"
NOT_EVALUATED_CAUSE_BY_CLASS = {
    CLS_FORGE: "a forge read failed during grading, so the checks that read it could not be evaluated",
    CLS_CEILING: "delegated work was still running when the harness stopped waiting",
    CLS_NOT_INDEPENDENT: "an earlier repetition's cards reached them, so they were not independent and were set aside",
}
# Lost cases that all ran the agent, but not of one class: a forge outage on
# some and the delegation ceiling or an earlier repetition's leftovers on others.
NOT_EVALUATED_CAUSE_RAN = "the agent ran, but the harness could not grade the result"
# While health.json's condition is storm: the same line post_health.py
# draws, so the comment and the brief agree on what the weather is.
BOX_NOT_EVALUATED_STORM = " — a quota storm is declared on the gate right now"
# A gate case that went red on the same run. The suite did not count it (its
# roster is the branch's; the dashboard's can be newer), so the heading stays
# ⚪, but the author is pointed at the run page before retesting. The outcome
# and the pointer only: no per-repetition verdict reaches the public comment.
BOX_NOT_EVALUATED_COLLAPSED = " Other cases also went red on this run; the run page has them."
FOOTER_NOT_EVALUATED = "Ran {minutes} min · [build log]({url})"
CONDITION_STORM = health.STORM
FOOTER = "Run {minutes} min · [build log]({url})"
# Replay in presubmits (EVAL_REPLAY_PRESUBMIT, hack/replay-proxy/README.md):
# one line for the build when a case's repetitions carry classify.py's
# `replay` marker. Outcome words and the run link only: no case, count or
# reason, as for the rest of this public comment (.agents/rules/
# public_surfaces.md); the run page names the cases and their counts.
REPLAY_MARK = "↺"
REPLAY_SERVED = "Some requests on this run were served from replay."
REPLAY_UNAVAILABLE = "Replay counts are unavailable for part of this run."

UTC = timezone.utc


def log(message: str) -> None:
    print(message, file=sys.stderr)


def plural(count: int, one: str, many: str | None = None) -> str:
    return one if count == 1 else (many or one + "s")


# --------------------------------------------------------------------------- #
# Selecting runs
# --------------------------------------------------------------------------- #


class Red:
    """One red run and what the comment needs to know about it."""

    def __init__(self, raw: dict, verdict: dict, admitted: frozenset):
        self.raw = raw
        self.run = health.Run(raw)
        self.cases = [c for c in verdict.get("cases") or [] if c.get("outcome")]
        for case in self.cases:
            case["admitted"] = case.get("admitted", True) and (not admitted or case["case"] in admitted)
        self.failed = [c for c in self.cases if c["outcome"] == OUTCOME_FAILED and c["admitted"]]
        self.held_out_failed = [c for c in self.cases if c["outcome"] == OUTCOME_FAILED and not c["admitted"]]
        self.matches_incident = bool(verdict.get("matches_incident"))

    @property
    def judged(self) -> bool:
        """No admitted case collapsed, and the only rung that blocked is the judged one. A run from before
        collect.py recorded the rungs has no field and is never this, so it reads as it did."""
        return not self.failed and self.raw.get(RED_RUNGS_KEY) == JUDGED_RUNGS

    @property
    def hard(self) -> bool:
        return not self.failed and not self.judged

    @property
    def graded(self) -> list[dict]:
        return [c for c in self.cases if c["outcome"] in (OUTCOME_PASSED, OUTCOME_PARTIAL, OUTCOME_FAILED)]

    @property
    def passed(self) -> int:
        return sum(1 for c in self.graded if c["outcome"] in (OUTCOME_PASSED, OUTCOME_PARTIAL))

    def theirs(self) -> list[dict]:
        return [c for c in self.failed if c.get("cls") in (CLS_SHARED, CLS_STORM)]

    def yours(self) -> list[dict]:
        return [c for c in self.failed if c.get("cls") == CLS_ONLY_THIS_PR]

    def unclear(self) -> list[dict]:
        return [c for c in self.failed if c.get("cls") not in (CLS_SHARED, CLS_STORM, CLS_ONLY_THIS_PR)]


def build_url(run: health.Run) -> str:
    """The build's link: the Console browser when the run says where it
    lives, Spyglass for a document from before that field."""
    if run.gcs_base:
        return links.console_url(run.gcs_base)
    return BUILD_LOG_URL.format(pr=run.pr, build_id=run.build_id)


def is_red(run: health.Run) -> bool:
    """FAILURE, with tasks, and at least one graded or safeguard-blocked
    repetition: not aborted, not a setup death, not a suite the storm or a
    forge outage emptied, and not a run the suite itself said it could not
    evaluate (module docstring). A safeguard-blocked repetition (rung 2,
    FORGE_SAFEGUARD_MARKER) counts because it reds the run without being
    graded; an `infra` forge repetition does not."""
    return (
        run.result == health.RUN_FAILURE
        and run.full
        and (any(task.graded for task in run.tasks) or run.safeguard_reps > 0)
        and not run.not_evaluated
    )


def is_commented_on(run: health.Run) -> bool:
    """A red, a lost pod, a deadline kill, or a not-evaluated run: the four
    shapes that get a comment, each a FAILURE to Prow (health.Run keys all
    four on `result`; an aborted build gets no comment whatever it carries)."""
    return is_red(run) or run.lost_pod or run.deadline_kill or run.not_evaluated


def newest_red_per_pr(data: dict, since: datetime, now: datetime) -> list[dict]:
    """The newest red, lost, deadline-killed or not-evaluated run per pull request among
    those finishing in (since, now]."""
    newest: dict = {}
    # The gate's runs only (tiers.py): a GitLab lane run carries the pull
    # request number too, and its red is not the gate's.
    for raw in tiers.presubmit_runs([r for r in data.get("runs") or [] if isinstance(r, dict)]):
        run = health.Run(raw)
        if run.pr is None or not run.finished or not (since < run.finished <= now) or not is_commented_on(run):
            continue
        current = newest.get(run.pr)
        if current is None or run.finished > health.Run(current).finished:
            newest[run.pr] = raw
    return [newest[pr] for pr in sorted(newest)]


# --------------------------------------------------------------------------- #
# Rendering (GitHub Markdown)
# --------------------------------------------------------------------------- #


def cause_text(health_doc: dict) -> str:
    """post_health.cause_sentence, except that a shared break names no case,
    a delegation ceiling counts no repetitions, and a storm prints no
    repetition count or reason: the incident's `causes` are the reps' own
    words, which this comment keeps off the public record."""
    incident = health_doc.get("incident") or {}
    since = post_health.clock(post_health.parse_iso(health_doc.get("since")))
    if health_doc.get("condition") == health.SHARED_BREAK:
        return SHARED_BREAK_CAUSE.format(since=since, prs=len(incident.get("prs") or []))
    if health_doc.get("condition") == health.DELEGATION_CEILING:
        start, end = post_health.parse_iso(incident.get("window_start")), post_health.parse_iso(incident.get("window_end"))
        window = post_health.clock_range(start, end) if start and end else CEILING_WINDOW_SINCE.format(since=since)
        return CEILING_PUBLIC_CAUSE.format(prs=len(incident.get("prs") or []), window=window)
    if health_doc.get("condition") == health.STORM:
        return post_health.cause_sentence(dict(health_doc, incident={k: v for k, v in incident.items() if k != STORM_CAUSES_KEY}))
    return post_health.cause_sentence(health_doc)


def brief_link(health_doc: dict) -> str:
    """The incident brief's URL with no case names in it (post_health's
    public_brief_link, shared with the tracking issue)."""
    return post_health.public_brief_link(health_doc)


def health_box(red: Red, health_doc: dict) -> str:
    """The paragraph that answers "is it me?"."""
    state = health_doc.get("state")
    incident = state not in (None, health.GREEN)
    since = post_health.parse_iso(health_doc.get("since"))
    links = [LINK_RUN.format(url=post_health.run_link(red.run.build_id))]
    if incident:
        links.append(LINK_BRIEF.format(url=brief_link(health_doc)))
    if red.judged:
        text = JUDGED_REGRESSION + (HELD_OUT_NOTE if red.held_out_failed else "")
        return f"> {text} {' · '.join(links)}"
    if red.hard:
        text = HARD_FAILURE
        if red.held_out_failed:
            text += HELD_OUT_NOTE
        # Only on a run that carries the outage's signature (health.py rule
        # 2c): a hard failure without it is a real trip the outage does not
        # explain. cause_text falls through to post_health.cause_sentence,
        # whose forge-outage sentence carries no repetition count.
        if incident and health_doc.get("condition") == health.FORGE_OUTAGE and red.run.forge_reps >= health.FORGE_RUN_SIGNATURE_REPS:
            text += " " + BOX_DEGRADED.format(since=post_health.clock(since, weekday=True), cause=cause_text(health_doc))
        return f"> {text} {' · '.join(links)}"

    theirs, yours, unclear = red.theirs(), red.yours(), red.unclear()
    sentences = []
    incident_doc = health_doc.get("incident") or {}
    recovering = bool(health_doc.get("recovering"))
    other_outage = incident and state == health.OUTAGE and health_doc.get("condition") != health.SHARED_BREAK
    if other_outage:
        # Dated from the outage's first kill, as the deadline comment is.
        start = post_health.parse_iso(incident_doc.get("first_kill") or incident_doc.get("window_start")) or since
        sentences.append((BOX_RECOVERING_OTHER if recovering else BOX_OUTAGE_OTHER).format(since=post_health.clock(start, weekday=True), cause=cause_text(health_doc)))
    if incident and theirs:
        if state == health.OUTAGE and health_doc.get("condition") == health.SHARED_BREAK:
            prs = len(incident_doc.get("prs") or [])
            sentences.append(BOX_OUTAGE.format(since=post_health.clock(since, weekday=True), prs=prs))
        elif not other_outage:
            sentences.append(BOX_DEGRADED.format(since=post_health.clock(since, weekday=True), cause=cause_text(health_doc)))
        if not yours and not unclear:
            sentences.append(ALL_THEIRS_RECOVERING if other_outage and recovering else ALL_THEIRS)
        else:
            yours_text = SOME_YOURS_AND_UNCLEAR if (yours and unclear) else (SOME_YOURS if yours else SOME_UNCLEAR)
            sentences.append(SOME_THEIRS.format(yours_text=yours_text))
    else:
        if not other_outage:
            sentences.append(BOX_HEALTHY if not incident else BOX_DEGRADED.format(since=post_health.clock(since, weekday=True), cause=cause_text(health_doc)))
        if theirs:
            sentences.append(SHARED_NO_INCIDENT)
        if yours:
            sentences.append(YOURS_ONLY)
            sentences.append(LOOKS_YOURS)
        if unclear:
            sentences.append(UNEXPLAINED)
    return "> " + " ".join(sentences + [" · ".join(links)])


def replay_lines(cases: list[dict], build_id: str) -> list[str]:
    """The replay line and its blank line, or nothing when no case carries
    a replay marker (replay off, or every request live). Display only:
    nothing the heading or the box says depends on it."""
    markers = [c.get("replay") for c in cases if isinstance(c.get("replay"), dict)]
    served = any(m.get("served") for m in markers)
    unavailable = any(m.get("unavailable") for m in markers)
    if not served and not unavailable:
        return []
    sentences = [REPLAY_MARK]
    if served:
        sentences.append(REPLAY_SERVED)
    if unavailable:
        sentences.append(REPLAY_UNAVAILABLE)
    sentences.append(LINK_REPLAY.format(url=post_health.run_link(build_id)))
    return [f"> {' '.join(sentences)}", ""]


def render_comment(red: Red, health_doc: dict) -> str:
    heading = HEADING_JUDGED if red.judged else HEADING_HARD if red.hard else HEADING
    lines = [MARKER, heading, "", health_box(red, health_doc), ""]
    lines += replay_lines(red.cases, red.run.build_id)
    # No grading text: the check's reason (`reps[].reason`) and the agent's
    # words (`reps[].excerpt`) are the detail the smoke keeps off the public
    # record (docs/ci-health.md, "The smoke lanes log to"). The run link in
    # the box carries both for a project reader.
    wall = red.run.wall_clock
    minutes = int(wall.total_seconds() // 60) if wall else "?"
    lines.append(FOOTER.format(minutes=minutes, url=build_url(red.run)))
    return "\n".join(lines) + "\n"


def render_deadline_comment(run: health.Run, health_doc: dict) -> str:
    """The deadline-kill comment: when Prow killed it, that no verdict was
    reached, and -- while the health condition is `deadline_kill` -- that the
    gate is down and the red is not the author's, or, during the hold that
    follows the outage, that this kill holds the gate back and may be the
    branch's."""
    incident = health_doc.get("incident") or {}
    on = health_doc.get("condition") == health.DEADLINE_KILL and health_doc.get("state") != health.GREEN
    recovering = on and bool(health_doc.get("recovering"))
    down = on and not recovering
    # The outage's first kill (health.py keeps it across ticks as the window
    # slides), as the issue title dates it; the document's `since` is the
    # tick that declared the state, after the third kill.
    since = post_health.clock(post_health.parse_iso(incident.get("first_kill") or incident.get("window_start") or health_doc.get("since")), weekday=True)
    counts = dict(runs=incident.get("runs", 0), prs=len(incident.get("prs") or []), since=since)
    tail = BOX_DEADLINE_DOWN.format(**counts) if down else BOX_DEADLINE_RECOVERING.format(**counts) if recovering else BOX_DEADLINE_QUIET
    links = [LINK_DETAILS.format(url=post_health.run_link(run.build_id))]
    if on:
        links.append(LINK_BRIEF.format(url=brief_link(health_doc)))
    box = BOX_DEADLINE.format(minutes=int(health.PROW_JOB_TIMEOUT.total_seconds() // 60), when=post_health.clock(run.finished)) + tail
    wall = run.wall_clock
    minutes = int(wall.total_seconds() // 60) if wall else "?"
    lines = [
        MARKER,
        HEADING_DEADLINE,
        "",
        f"> {box} {' · '.join(links)}",
        "",
        FOOTER_DEADLINE.format(minutes=minutes, url=build_url(run)),
    ]
    return "\n".join(lines) + "\n"


def render_lost_comment(run: health.Run, health_doc: dict) -> str:
    """The lost-pod comment: the node and the time, and -- while the health
    condition is `lost_pods` -- that it is part of a build-cluster event."""
    incident = health_doc.get("incident") or {}
    in_event = health_doc.get("condition") == CONDITION_LOST_PODS and health_doc.get("state") != health.GREEN
    shape = BOX_LOST_EVENT if incident.get("event") else BOX_LOST_SOME
    event = shape.format(runs=incident.get("runs", 0), prs=len(incident.get("prs") or [])) if in_event else ""
    node = f" ({run.pod_node})" if run.pod_node else ""
    links = [LINK_DETAILS.format(url=post_health.run_link(run.build_id))]
    if in_event:
        links.append(LINK_BRIEF.format(url=brief_link(health_doc)))
    box = BOX_LOST.format(when=post_health.clock(run.finished), node=node, event=event)
    wall = run.wall_clock
    minutes = int(wall.total_seconds() // 60) if wall else "?"
    lines = [
        MARKER,
        HEADING_LOST,
        "",
        f"> {box} {' · '.join(links)}",
        "",
        FOOTER_LOST.format(minutes=minutes, url=build_url(run)),
    ]
    return "\n".join(lines) + "\n"


def not_evaluated_cause(lost: list[str], verdict: dict) -> str:
    """The box's cause clause: the named stage when every lost case carries
    the same class from NOT_EVALUATED_CAUSE_BY_CLASS, the ran-but-ungraded
    wording when they carry several of those classes, the never-ran wording
    otherwise (a lost case the verdict does not list included)."""
    classes = {c.get("case"): c.get("cls") for c in verdict.get("cases") or []}
    found = {classes.get(name) for name in lost}
    if len(found) == 1:
        return NOT_EVALUATED_CAUSE_BY_CLASS.get(found.pop(), NOT_EVALUATED_CAUSE)
    if found and found <= set(NOT_EVALUATED_CAUSE_BY_CLASS):
        return NOT_EVALUATED_CAUSE_RAN
    return NOT_EVALUATED_CAUSE


def render_not_evaluated_comment(run: health.Run, verdict: dict, health_doc: dict) -> str:
    """The not-evaluated comment: that cases the suite could not grade were
    lost to infrastructure (unnamed: the pull request is public), that
    nothing about the change is implied, and when to retest -- with the
    storm named while health.json's condition is `storm`."""
    in_storm = health_doc.get("condition") == CONDITION_STORM and health_doc.get("state") != health.GREEN
    storm = BOX_NOT_EVALUATED_STORM if in_storm else ""
    lost = list(verdict.get("not_evaluated") or run.not_evaluated_cases)
    recorded = {c.get("case") for c in verdict.get("cases") or []}
    cause = not_evaluated_cause(lost, verdict)
    if cause != NOT_EVALUATED_CAUSE:
        # The storm is the never-ran shape's weather; beside another stage
        # it would read as that stage's cause.
        storm = ""
    if lost and recorded and recorded <= set(lost):
        box = BOX_NOT_EVALUATED_EVERY.format(cause=cause, storm=storm)
    else:
        box = BOX_NOT_EVALUATED.format(cause=cause, storm=storm)
    collapsed = [c for c in verdict.get("cases") or [] if c.get("outcome") == OUTCOME_FAILED and c.get("admitted", True)]
    if collapsed:
        box += BOX_NOT_EVALUATED_COLLAPSED
    links = [LINK_DETAILS.format(url=post_health.run_link(run.build_id))]
    if storm:
        links.append(LINK_BRIEF.format(url=brief_link(health_doc)))
    wall = run.wall_clock
    minutes = int(wall.total_seconds() // 60) if wall else "?"
    lines = [
        MARKER,
        HEADING_NOT_EVALUATED,
        "",
        f"> {box} {' · '.join(links)}",
        "",
        *replay_lines(list(verdict.get("cases") or []), run.build_id),
        FOOTER_NOT_EVALUATED.format(minutes=minutes, url=build_url(run)),
    ]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# Posting
# --------------------------------------------------------------------------- #


def find_comment(gh: ghcli.Gh, pr: int) -> int | None:
    comments = gh.call("GET", gh.path(f"{COMMENTS_PATH.format(pr=pr)}?per_page={COMMENTS_PAGE_SIZE}"), paginate=True)
    for comment in comments or []:
        if isinstance(comment, dict) and str(comment.get("body") or "").startswith(MARKER):
            return comment.get("id")
    return None


def post(gh: ghcli.Gh, pr: int, body: str, known_id: int | None) -> int | None:
    """Edit the marked comment (the one remembered, else the one found), or
    post a new one. Returns the comment id, None when nothing landed.

    A marked comment that exists but could not be edited is never followed
    by a second one: an edit that fails while the search still finds the
    same comment is a transient, and the answer is None (retry next tick),
    not a duplicate. Only a remembered id the search no longer finds --
    the comment was deleted -- falls through to a new post."""
    comment_id = known_id or find_comment(gh, pr)
    if comment_id:
        edited = gh.call("PATCH", gh.path(COMMENT_PATH.format(comment_id=comment_id)), {"body": body})
        if edited is not None:
            return comment_id
        if not known_id:
            return None
        found = find_comment(gh, pr)
        if found == known_id:
            return None
        if found:
            return found if gh.call("PATCH", gh.path(COMMENT_PATH.format(comment_id=found)), {"body": body}) is not None else None
    if gh.dry_run:
        gh.call("POST", gh.path(COMMENTS_PATH.format(pr=pr)), {"body": body})
        return None
    created = gh.call("POST", gh.path(COMMENTS_PATH.format(pr=pr)), {"body": body})
    return created.get("id") if isinstance(created, dict) else None


# --------------------------------------------------------------------------- #
# One tick
# --------------------------------------------------------------------------- #


def tick(data: dict, health_doc: dict, state: dict | None, now: datetime, roster: health.Roster, gh: ghcli.Gh) -> tuple[dict, list[tuple[int, str, str]]]:
    """Returns (new state, [(pr, build_id, body)] rendered this tick)."""
    before = state or {}
    watermark_in = post_health.parse_iso(before.get("last_comment_tick")) or (now - FIRST_TICK_LOOKBACK)
    since = watermark_in - SCAN_OVERLAP
    comments = dict(before.get("comments") or {})
    # The gate's runs only (tiers.py): a nightly run has no pull request, so
    # left in it would count as "another PR's" pass in the only-this-PR line.
    runs = tiers.presubmit_runs([r for r in data.get("runs") or [] if isinstance(r, dict)])
    rendered = []
    retry_from = None
    for raw in newest_red_per_pr(data, since, now):
        run = health.Run(raw)
        key = str(run.pr)
        entry = comments.get(key, {})
        if entry.get("build_id") == run.build_id:
            continue  # never twice for the same build (nor after giving up on it)
        if run.lost_pod:
            body = render_lost_comment(run, health_doc)
        elif run.deadline_kill:
            body = render_deadline_comment(run, health_doc)
        elif run.not_evaluated:
            admitted = roster.at(run.started or run.finished)
            verdict = classify.classify_run(raw, runs, health_doc, now, admitted=admitted)
            body = render_not_evaluated_comment(run, verdict, health_doc)
        else:
            admitted = roster.at(run.started or run.finished)
            verdict = classify.classify_run(raw, runs, health_doc, now, admitted=admitted)
            red = Red(raw, verdict, admitted)
            body = render_comment(red, health_doc)
        rendered.append((run.pr, run.build_id, body))
        known = entry.get("comment_id")
        comment_id = post(gh, run.pr, body, known)
        if comment_id is None and not gh.dry_run:
            failures = int(entry.get("failures") or 0) + 1
            if failures >= MAX_POST_FAILURES:
                log(f"warning: no comment landed on #{run.pr} for build {run.build_id} after {failures} attempts; giving up on this build")
                comments[key] = {"comment_id": known, "build_id": run.build_id, "failures": failures, "at": health.iso(now)}
            else:
                log(f"warning: no comment landed on #{run.pr} for build {run.build_id} (attempt {failures}); retried next tick")
                comments[key] = {**entry, "failures": failures, "at": health.iso(now)}
                retry_from = min(retry_from or run.finished, run.finished)
            continue
        comments[key] = {"comment_id": comment_id or known, "build_id": run.build_id, "at": health.iso(now)}
    cutoff = now - STATE_RETENTION
    comments = {pr: entry for pr, entry in comments.items() if (post_health.parse_iso(entry.get("at")) or now) >= cutoff}
    watermark = retry_from - RETRY_BACKOFF if retry_from else now
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "last_comment_tick": health.iso(watermark),
        "comments": comments,
        "updated_at": health.iso(now),
    }, rendered


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=pathlib.Path, required=True, help="data.json (schema v1)")
    parser.add_argument("--health", type=pathlib.Path, required=True, help="the health.json health.py wrote this tick")
    parser.add_argument("--state", required=True, help="this script's state: local path or gs:// object")
    # The pull requests' repository, not the issues' (ghcli.DEFAULT_REPO).
    parser.add_argument("--repo", default=ghcli.SOURCE_REPO, help="owner/repo the pull requests live in")
    parser.add_argument("--now", type=health.parse_when, help="evaluate as of this ISO 8601 time (default: data.json's generated_at, else the wall clock)")
    parser.add_argument("--admitted", help="comma-separated admitted roster (default: hack/eval/blocking-roster.txt)")
    parser.add_argument("--blocking-roster", "--ci-eval-script", dest="blocking_roster", type=pathlib.Path, default=health.BLOCKING_ROSTER_FILE, help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true", help="print the comments instead of posting; still updates --state")
    return parser.parse_args(argv)


def main(argv=None, runner=subprocess.run, gh_runner=None) -> int:
    args = parse_args(argv)
    data = health.load_json(args.data)
    health_doc = health.load_json(args.health)
    if data is None or health_doc is None:
        log(f"ERROR: {args.data} and {args.health} must both be readable JSON objects")
        return 1
    roster = health.Roster.fixed(name for name in args.admitted.split(",") if name) if args.admitted else health.Roster.from_file(args.blocking_roster)
    now = args.now or health.parse_iso(data.get("generated_at")) or datetime.now(UTC)
    gh = ghcli.Gh(args.repo, gh_runner or runner, dry_run=args.dry_run)
    state = post_health.read_state(args.state, runner)
    new_state, rendered = tick(data, health_doc, state, now, roster, gh)
    for pr, build_id, body in rendered:
        if args.dry_run:
            log(f"--dry-run: would comment on #{pr} (build {build_id})\n{body}")
    post_health.write_state(args.state, new_state, runner)
    log(f"gate comments: {len(rendered)} {plural(len(rendered), 'run')} (red, lost or not evaluated) since {state.get('last_comment_tick') if state else 'the first tick'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

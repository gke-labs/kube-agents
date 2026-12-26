#!/usr/bin/env python3
"""
resolver.py — Deterministic helper script for the github-issue-resolver skill.

Label management, the sweep that unsticks abandoned investigations, the poll
that picks the next issue worth a model turn, and the report that closes it.

Every forge call goes through the version-control verbs on the credential
broker rather than through a CLI. The credential lives on the broker's side of
the boundary and is never on this one; the vocabulary — `issue-list`,
`issue-update`, `label-ensure` — is the neutral one, so nothing in this file
names, or needs to know, which forge answered.
"""

import argparse
import bisect
import concurrent.futures
import contextlib
import datetime
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

# The shared scripts dir holds vcs_client (docker-entrypoint.sh keeps executable
# scripts shared across profiles rather than copying them into each one). The
# third entry is the same directory in a source checkout. Mirrors fleet-audit's
# audit_report, which needs the same modules for the same reason.
# Off when this file is the trusted copy -- see the same block in vcs_client.py.
TRUSTED_CLOSURE = "/opt/vcs/libexec/platform"
if not str(Path(__file__).resolve()).startswith(TRUSTED_CLOSURE + "/"):
    sys.path.append("/opt/defaults/scripts")
    sys.path.append("/opt/data/scripts")
sys.path.append(str(Path(__file__).resolve().parents[3] / "scripts"))

# `sandbox_exec` has no import-time dependency on anything under /opt — the yaml
# it needs to read the managed config is imported inside the function that reads
# it, and a missing config just means "no sandbox".
import sandbox_exec  # noqa: E402 — needs the sys.path lines above
import untrusted_text  # noqa: E402 — needs the sys.path lines above
import vcs_client  # noqa: E402 — needs the sys.path lines above
from gitops_workspace import (  # noqa: E402 — needs the sys.path lines above
    GITOPS_STATE_READ_TIMEOUT_SECONDS,
    get_managed_repos,
    is_valid_repo_slug,
    qualify,
)

SCRATCH_DIR = "/opt/data/scratch"

#: The reason reported for a broker failure that carries no code of its own:
#: the broker unreachable, its token volume unprojected, `CREDENTIAL_PROXY_URL`
#: unset, an answer that is not JSON. Every one of those is a fault on this side
#: of the seam, and none of them is `FORGE_CALL_FAILED` -- that is the broker's
#: own word for a forge that did not answer *it*, and reporting it here sent an
#: operator to the forge for a broker that was restarting.
BROKER_UNREACHABLE = "BROKER_UNREACHABLE"

# Which copy of this file the forwarded `poll` runs, and it is deliberately not
# the one the model has. The image also bakes the skills tree into
# /opt/defaults/skills and the entrypoint stages it onto the volume under
# $HERMES_HOME (/opt/data in the sandbox). Under the operator that copy is
# root-owned and mounted read-only, but it sits on the model's volume: outside
# the operator the model can rename the tree aside and put its own there, and
# older entrypoints gave it to uid 1000. `_forward` crosses as `hermes`, which
# holds the cron's credential and a 0700 home the model must not be able to
# author into, so it must not execute anything the model can write -- the rule
# deploy/sandbox/Dockerfile states above its /opt/defaults chown. So the
# forwarded path is the root-owned staging the
# Dockerfile builds, whose whole import closure is staged with it and checked at
# build time by deploy/sandbox/trusted-closure-guard.py. Same constant, same
# reason and the same directory as `forge.SANDBOX_FORGE`.
SANDBOX_RESOLVER = "/opt/vcs/libexec/platform/resolver.py"

# Bounds the ssh hop around a forwarded subcommand. A poll nobody gave a run
# limit (`poll` with no `--walk`) visits every managed repository and gets this
# much for each; `claim` and `transition` name one issue and get it once. The
# gate's poll carries its own limit instead (`POLL_FINISH_SECONDS`). The margin
# is what makes this hop fire before the caller's own timeout, so a hung hop is
# reported as `SANDBOX_UNREACHABLE` rather than killed from outside -- an outer
# kill reaches this process and orphans the ssh child. What that margin has to
# be large enough for is below.
FORWARD_TIMEOUT_PER_REPO_S = 300

# What the margin has to cover, and it is not a round number: the gate starts
# its clock at `subprocess.run`, and everything this process does before
# `sandbox_exec.run` is entered is spent inside that window. For a poll with
# no run limit (the worker's, and the one the gate falls back to for a resolver
# that cannot walk) nearly all of it is one thing -- this process's own
# `get_managed_repos()`, a ConfigMap read bounded by the timeout below, which
# sizes the hop. A walking poll's hop is sized by its run limit, so neither
# side reads the list before the hop and the margin is spare there. A fixed 15
# did not cover it: on a slow API server -- which is exactly when that read is
# slow -- the gate's kill landed first, and an outer kill reaches this process
# and orphans the ssh child, leaving the far-side `poll` and its stale-issue
# writes running unattended while the tick reports no output rather than
# `SANDBOX_UNREACHABLE`. That is the inversion this margin exists to prevent, so
# it is sized off the read rather than guessed above it. The remaining 15 is
# interpreter startup and the argv handling either side of the read.
#
# The read's own failure is deliberately left undersizing the hop: `repos` falls
# back to 1, so on a fleet of three the hop of a poll with no run limit gets
# 255s against the 900 the gate waits for it.
# That errs in the safe direction -- this process fires first, reports
# `SANDBOX_UNREACHABLE` and reaps its child -- and the count it would need to do
# better is one the gate does not pass down.
FORWARD_TIMEOUT_MARGIN_S = GITOPS_STATE_READ_TIMEOUT_SECONDS + 15

# The name the gate's poll gives the broker's forge-call budget for every call
# it makes, so the poll gives way when the forge's quota runs short. A copy of
# `forge_budget.JOB_ISSUE_POLL` rather than an import, for the reason this file
# imports little: it is forwarded into the sandbox, where every import has to
# be in the root-owned closure. `test_resolver` pins the two equal.
FORGE_JOB_ISSUE_POLL = "issue-poll"

# The refusal a call gets when the broker held it for budget, or the forge
# itself refused it for rate limit. A walking poll leaves the repositories on
# that quota for a later run and goes on with the others.
RATE_LIMITED = "FORGE_RATE_LIMITED"

# How many repositories a poll asks at once. The forge calls of one repository
# stay in order; five repositories are in flight together.
POLL_REPOS_AT_A_TIME = 5

# What a walking poll may still spend after its run limit: the repositories in
# flight when the limit passed, an escalation under way, and the answer's way
# back over the hop. The forwarded poll's hop is bounded by the
# run limit plus this, and the gate waits `FORWARD_TIMEOUT_MARGIN_S` longer
# (`github_scan_gate.RESOLVER_TIMEOUT_S`; `test_resolver` pins the sum).
POLL_FINISH_SECONDS = 60
# How that allowance is spent, counted from the start of the poll, the read of
# the repository list included. A repository still in flight this long after
# the run limit is left unfinished and visited again by a later run; a stale
# claim's escalation under way is waited for until the second mark. A walking
# poll does not read the chosen issue's comments. What is left of
# `POLL_FINISH_SECONDS` is for the hop to connect and to carry the answer back.
POLL_VISIT_GRACE_SECONDS = 20
POLL_ANSWER_GRACE_SECONDS = 40
# The longest run limit a walking poll takes: a day. A longer one is cut to
# this, so the waits and the hop's timeout sized from it stay below what a
# thread's wait and a subprocess's timeout accept.
POLL_RUN_SECONDS_MOST = 86400

# How many quotas a walking poll keeps a place of their own for. A quota that
# refuses for rate limit is left behind with the repository to continue at, and
# the walk goes on with the other quotas; with this many left behind, the next
# one stops the walk where it is.
POLL_BEHIND_MOST = 32
# The part of a run's limit the quotas left behind may use before the walk
# goes on. Without it a quota with a small allowance and a long place took
# every run to its limit, and the walk, and the quotas with room, never moved.
# The time the walk leaves over goes back to the quotas left behind.
POLL_BEHIND_RUN_SHARE = 0.5
POLL_WHOLE_RUN_SHARE = 1.0
# The part of a run's limit one set of visits is waited for. A repository still
# in flight then is left unfinished, and the run goes on past its quota: the
# other quotas are visited with the time that is left, and the position, or its
# quota's place, stays at the unfinished repository, so the next run visits it,
# and where the position stayed what this run visited beyond it, again. A visit
# that never ends costs each of two runs that wait, and the second visits of
# what the first went on to.
POLL_VISIT_WAIT_SHARE = 0.5
# How many repositories left unfinished a run reports, to be handed back to the
# next one. A repository a run is handed and leaves unfinished again is passed:
# the position moves beyond it, the answer names it unreachable, and the next
# round visits it again. Where the run does not move beyond it (the position
# stays at an earlier one, or its quota's place does), it is not named and
# stays handed on. Only a visit waited for the whole of
# `POLL_VISIT_WAIT_SHARE` counts, the first time and the second: one the run's
# end cut short is neither reported nor passed.
POLL_UNFINISHED_MOST = 8
# How many repositories whose one listing was truncated a run reports, to be
# handed back to the next one, which lists each with the two filtered calls and
# no first listing. One past this many takes the first listing as well.
POLL_LARGE_MOST = 64
# A repository kept as large takes the one listing again, as a test, on every
# this-many-th visit since it was kept or last tested, and is forgotten when
# that listing is whole, or at any visit that finds its forge has no issue
# tracker. A smaller number finds a repository that shrank sooner; a larger
# one spends less on a repository that stays full, such as one
# on GitHub with few issues and a page of open pull requests, whose test visit
# takes three calls where the others take two.
POLL_LARGE_TEST_EVERY = 6
# A name longer than this is not one the poll saved.
POLL_NAME_MAX_CHARS = 512
REPO_NAME_SEPARATOR = "/"
# `owner/name` is two segments; a name with a host in front has more.
BARE_NAME_SEGMENTS = 2
# A quota left behind keeps two names: the repository to continue at, and the
# last one the walk had still to visit.
WALK_PLACE_NAMES = 2

# What one repository's visit ended as (`_visit`).
_VISIT_HELD = "held"
_VISIT_UNTRACKED = "untracked"
_VISIT_REFUSED = "refused"
_VISIT_LISTED = "listed"
_VISIT_UNFINISHED = "unfinished"
_VISIT_PASSED = "passed"

# What one visit asks of `_large` for its repository (`_visit`): nothing,
# forget it, start its count at 0, or add one to its count.
_LARGE_SAME = ""
_LARGE_DROP = "drop"
_LARGE_RESET = "reset"
_LARGE_COUNT = "count"

# The escalations of stale claims under way: the comment sent, the label move
# not yet answered. A walking poll starts none once its run limit has passed
# (`_escalate_until`, a clock time) and waits for the ones under way before it
# answers, so a visit its deadline leaves behind is not left between the two.
_escalations = threading.Condition()
_escalations_under_way = 0
_escalate_until: float | None = None
# The visits a poll with a deadline has started and that have not ended, and
# whether that poll has answered. A visit the deadline left goes on after the
# answer: the job name and the escalation limit stay as the poll set them until
# the last such visit has ended, so its calls are still the poll's, at the
# poll's priority, and it begins no escalation.
_visits = threading.Lock()
_visits_under_way = 0
_poll_answered = True

#: The fault's sentence when every repository a poll reached refused and the
#: refusals disagree. The first two are a whole pass; the other two are a
#: walking run that reached only part of the list before its time limit.
ALL_REFUSED = "every managed repository refused the listing"
ALL_TRACKED_REFUSED = "every managed repository with an issue tracker refused the listing"
ALL_REACHED_REFUSED = "{reached} of {managed} repositories checked, all refused"
ALL_REACHED_TRACKED_REFUSED = "{reached} of {managed} repositories checked; all with an issue tracker refused"
#: What a walking run that reached only part of the list adds when its
#: repositories all refused in the same words, so the one sentence is not read
#: as the whole install's.
REACHED_OF_MANAGED = "{message}; {reached} of {managed} repositories checked"
#: What ends the shared message before that addition is joined to it.
MESSAGE_END = ". "

#: A poll over this many repositories or fewer answers with every name, as it
#: always has. Over it, a plain poll (the one the skill has the model run)
#: names only the repositories that need attention and counts the quiet ones:
#: at 2,000 repositories the names of the quiet ones were about 60 KB of every
#: answer. The walking poll, which only the gate's program reads, is unchanged.
FULL_LIST_MOST = 50
#: Asks a plain poll for every name whatever the size of the list.
ALL_REPOSITORIES_FLAG = "--all-repositories"
#: The fields that hold one name for each quiet repository, and what a poll
#: over a long list answers with in their place.
MANAGED_REPOS_FIELD = "managed_repos"
UNTRACKED_REPOS_FIELD = "untracked_repos"
REPOSITORY_SUMMARY_FIELD = "repository_summary"
#: Each pair is the form for a count of one, then for any other count.
SUMMARY_TOTALS = "{checked:,} repositories checked, {attention}"
SUMMARY_ATTENTION = ("{count:,} needs attention", "{count:,} need attention")
SUMMARY_QUIET = ("{count:,} repository checked and quiet", "{count:,} repositories checked and quiet")
SUMMARY_UNTRACKED = (
    "{count:,} of them has no issue tracker or no labels",
    "{count:,} of them have no issue tracker or no labels",
)
SUMMARY_NAMES = (
    "every repository that needs attention is named in this answer; the quiet ones are "
    "counted, not named. Run `poll " + ALL_REPOSITORIES_FLAG + "` for every name"
)
#: The answer that found an issue says only what it knows of the others: they
#: answered. Some may hold other open issues, so they are not called quiet.
SUMMARY_FOUND_NAMED = (
    "{count:,} is named in this answer: the repository of the issue chosen",
    "{count:,} are named in this answer: the repository of the issue chosen and every unreachable one",
)
SUMMARY_FOUND_REST = (
    "the other {count:,} answered and is not named; it may hold other open issues, which a later poll picks up",
    "the other {count:,} answered and are not named; some may hold other open issues, which a later poll picks up",
)
SUMMARY_FOUND_FLAG = "`poll " + ALL_REPOSITORIES_FLAG + "` names the ones with no issue tracker or no labels"
SUMMARY_JOIN = "; "

# The arguments of a walking poll, and the part of its answer that says how far
# it got. Only `github_scan_gate` passes them and reads it: a poll run without
# `--walk` takes no position, has no limit, names no job and answers as before.
WALK_FLAG = "--walk"
WALK_AFTER_FLAG = "--after"
WALK_BEHIND_FLAG = "--behind"
WALK_TURN_FLAG = "--turn"
WALK_UNFINISHED_FLAG = "--unfinished"
WALK_LARGE_FLAG = "--large"
WALK_RUN_SECONDS_FLAG = "--run-seconds"
WALK_FIELD = "walk"
WALK_AFTER_FIELD = "after"
WALK_BEHIND_FIELD = "behind"
WALK_TURN_FIELD = "turn"
WALK_UNFINISHED_FIELD = "unfinished"
WALK_LARGE_FIELD = "large"
WALK_FINISHED_FIELD = "finished"
WALK_SEEN_FIELD = "seen"
WALK_OF_FIELD = "of"
WALK_STOPPED_FIELD = "stopped"
WALK_HELD_AT_FIELD = "held_at"
WALK_STOPPED_BY_TIME = "time"
WALK_STOPPED_BY_HOLD = "held"

IN_PROGRESS = "status:in-progress"
ESCALATION_NEEDED = "status:escalation-needed"

# The labels this skill maintains, and what each one means to a human reading
# the repository rather than to the code.
STATUS_LABELS = (
    (
        IN_PROGRESS,
        "FBCA04",
        "Currently being actively investigated by the Platform Agent",
    ),
    (
        "status:resolved",
        "0E8A16",
        "Issue resolved autonomously by Platform Agent",
    ),
    (
        ESCALATION_NEEDED,
        "B60205",
        "Issue requires human review/SRE action",
    ),
    (
        "agent:ignore",
        "E99695",
        "Permanently ignored by automated issue resolvers",
    ),
)

# An investigation that has not touched its issue in this long has crashed or
# been forgotten, and the label it left behind is hiding the issue from the
# poll that would otherwise pick it up again.
STALE_AFTER_SECONDS = 7200

# The labels that mean "not this poll's to take". The first four are this
# skill's own bookkeeping. `agent:audit` marks a fleet-audit ledger, which that
# skill owns and rewrites in place on every run; `agent:delivery-watch` is the
# same shape one job over — the ledger `chat_delivery_watch.py` keeps of
# scheduled reports that stopped reaching chat, edited and closed by that job
# alone. Asked of the forge as `issue list --without-labels`, not applied to a
# page here: a repository with a hundred claimed issues would otherwise answer
# with a page of exclusions and nothing left, which reads as a quiet
# repository. A walking poll applies them here to a listing that is the whole
# repository, and to no other (`ONE_PAGE_FIELD`).
SKIP_LABELS = [
    IN_PROGRESS,
    ESCALATION_NEEDED,
    "agent:ignore",
    "status:resolved",
    "agent:audit",
    "agent:delivery-watch",
    # Onboarding's first-run inventory report, filed by the Chat Agent's
    # delivery stage when no chat thread took it (bootstrap_delivery.py):
    # a record to read, not a task to resolve.
    "agent:onboarding",
]

# How wide the poll looks before ranking. `comments` is deliberately not asked
# for at this width, and the two go together. Ranking by priority only reorders
# the rows the query returned, so at a limit of ten the ranking re-sorted an
# arbitrary handful and a P0 outside it was never a candidate — the delay the
# ranking was added to remove. A hundred covers the whole unaddressed backlog
# of a repository this agent is plausibly pointed at, and it is affordable
# because the comments are fetched once, for the winner, by `_fetch_comments`
# below: one list call plus one view call, against the ten issues' worth of
# comment round trips the old projection paid every tick.
#
# It is a window and not the backlog, and the edge is at the old end. The
# exclusions make this a search query, which is ordered `created desc`, so the
# hundred the poll ranks are the hundred newest unaddressed issues: on a
# repository holding more than that, the oldest fall outside the window and no
# tick considers them until enough newer ones are closed or labelled. A larger
# number does not remove that edge, only moves it -- what removes it is
# ordering the query by what the ranking is for, which the search grammar does
# not express.
POLL_WINDOW = 100

# A walking poll's one listing of a repository: every open issue, one forge
# request (`ONE_PAGE_FIELD`), the labels checked here. An answer that is
# truncated may not be the whole repository, and the two filtered calls follow.
ONE_PAGE_FIELD = "onePage"
SKIP_LABEL_NAMES = frozenset(name.casefold() for name in SKIP_LABELS)

# The job the calls of this process are named as: empty, or
# `FORGE_JOB_ISSUE_POLL` for the length of a walking poll.
_forge_job = ""

# The repositories a walking poll lists with the two filtered calls alone: the
# ones it was handed (`WALK_LARGE_FLAG`) and the ones whose one listing was
# truncated in this run. Each with the visits that listed it so since it was
# kept or last tested: the visit after `POLL_LARGE_TEST_EVERY` less one of them
# takes the one listing first, and the repository leaves when that is whole,
# or when a visit names it untracked. Changed in the poll's own thread alone
# (`_apply_large`): a visit says what it asks, and one left unfinished is not
# heard.
_large: dict = {}

# The combined request a walking poll asks before it lists a repository, when
# the gate says it runs the stuck-work check (`WALK_COMBINED_FLAG`): the
# broker's `batch-list` verb with the shape "open issues carrying none of
# these labels", the skip labels. A repository it answers with no row has
# nothing to pick up and is not listed. Any other answer (a row, a repository
# the forge has no answer for, a forge with no combined request) is followed by
# the visit the poll has always made. Copies of the names in `providers/base.py`
# rather than an import, for the reason at `FORGE_JOB_ISSUE_POLL`;
# `test_resolver_combined` pins them equal.
BATCH_VERB = "batch-list"
BATCH_REPOSITORIES_FIELD = "repositories"
BATCH_SHAPE_FIELD = "shape"
BATCH_ROWS_FIELD = "rows"
BATCH_LABEL_FIELD = "label"
BATCH_EXCLUDE_LABELS_FIELD = "excludeLabels"
BATCH_ISSUES_FIELD = "issues"
BATCH_COMPLETE_FIELD = "complete"
BATCH_UNLABELLED = "issues-unlabelled"
BATCH_LABELLED = "issues-labelled"
# Asks for combined requests alone: a repository on a forge with none is
# answered `combined: false` at no forge call, and a broker that read the field
# sends it back.
BATCH_COMBINED_FIELD = "combined"
BATCH_COMBINED_ONLY = "only"
# How many repositories one request names: one combined request's worth on
# GitLab for either issue shape (`BATCH_SIZES` in `providers/gitlab/forge.py`),
# so a refusal loses no answer that an earlier combined request gave.
POLL_BATCH_REPOS = 13
# One row says the repository has work, and the visit that follows lists it.
POLL_BATCH_ROWS = 1
# The stuck-work check asks for open issues carrying the in-progress label,
# the most rows a request may ask. A repository that answers that many may hold
# more, and takes the swept listing of `sweep_stale_issues`.
POLL_STUCK_ROWS = 20
# The part of a run's limit the stuck-work check may use before the walk
# starts. It is waited for `POLL_VISIT_GRACE_SECONDS` longer.
POLL_STUCK_RUN_SHARE = 0.25
# The gate's arguments for it, and the two parts of the walk's report: how many
# repositories the combined request answered with nothing to pick up, which
# every walking run reports so the gate knows this resolver takes the
# arguments, and how far a stuck-work check got.
WALK_COMBINED_FLAG = "--combined"
WALK_STUCK_FLAG = "--stuck"
WALK_STUCK_AFTER_FLAG = "--stuck-after"
WALK_COMBINED_FIELD = "combined"
WALK_STUCK_FIELD = "stuck"
STUCK_AFTER_FIELD = "after"
STUCK_DONE_FIELD = "done"

# What the combined request said of a repository in this run (`_combined_answer`).
_COMBINED_QUIET = "quiet"
_COMBINED_VISIT = "visit"
_COMBINED_HELD = "held"
# Whether this run asks the combined request, the set of names each
# repository's request holds, and each repository's answer. A forge is known here by
# `_forge_key`. One whose request was refused for rate limit is asked nothing
# more in this run, by the combined request or by a visit; one that refused it
# for any other reason, or has no combined request, is listed one repository at
# a time for the rest of the run.
_combined_on = False
_combined_sets: dict = {}
_combined_answers: dict = {}
_combined_held: set = set()
_combined_off: set = set()
# The forges of `_combined_off` whose request was refused or misanswered, as
# against the ones with no combined request: the stuck-work check sweeps their
# repositories one by one, since the walk may not reach them in this run. A
# forge is added here before it is added to `_combined_off`, so a check that
# reads it as off finds it refused.
_combined_refused: set = set()
# `_combined_lock` guards `_combined_locks` and the reset of a run. A forge's
# own lock, kept there, is held across the walk's request of that forge and
# guards its answers, so one request of the walk is in flight on a forge and a
# slow forge keeps no other forge's visits waiting. The stuck-work check's
# requests take no lock: it sends `POLL_REPOS_AT_A_TIME` of them at a time.
_combined_lock = threading.Lock()
_combined_locks: dict = {}
# Set when a stuck-work check has ended: a combined request of it that
# answers after that starts no escalation. A repository's sweep that had begun
# is finished.
_stuck_ended = threading.Event()


def refuse(
    reason: str, error: str, code: str | None = None, **fields: object
) -> None:
    """Report a fault as the JSON envelope every caller of this script reads.

    A traceback is not an answer. `github_scan_gate.py` renders `reason`
    through verbatim into the card it files, and the skill's own rules branch
    on it, so a fault that arrives as a stack trace on stderr is a fault
    nobody downstream can say anything about.
    """
    payload = {"status": "ERROR", "reason": reason, "error": error}
    if code:
        payload["code"] = code
    payload.update(fields)
    print(json.dumps(payload))
    sys.exit(1)


def _forward_timeout(args) -> int:
    """Seconds to allow the forwarded subcommand, sized like the caller's budget.

    The gate's `poll` carries a run limit and gets that plus
    `POLL_FINISH_SECONDS`, whatever the size of the fleet. A `poll` with no
    limit visits every managed repository and gets the per-repository ceiling
    for each. `claim` and `transition` name a single issue, so they get the
    one-repository ceiling and do not pay a ConfigMap read to find that out.
    That read is not free and it is on the model's path for those two.
    """
    repos = 1
    if getattr(args, "subcommand", "") == "poll":
        run_seconds = _run_limit(args)
        if run_seconds is not None:
            # A walking poll stops itself, so its hop is sized by its own
            # limit and not by a read of the repository list.
            return run_seconds + POLL_FINISH_SECONDS
        try:
            repos = max(1, len(get_managed_repos()))
        except Exception:
            repos = 1
    return repos * FORWARD_TIMEOUT_PER_REPO_S - FORWARD_TIMEOUT_MARGIN_S


def _run_limit(args) -> int | None:
    """The run limit of the parsed `poll` in `args`, or None when it has none.

    Only a walking poll has one. A limit that is no positive whole number is
    no limit, and one above `POLL_RUN_SECONDS_MOST` is that many seconds. The
    hop, `handle_poll` and the walk all read the limit here.
    """
    run_seconds = getattr(args, "run_seconds", None)
    if not getattr(args, "walk", False) or not isinstance(run_seconds, int) or run_seconds <= 0:
        return None
    return min(run_seconds, POLL_RUN_SECONDS_MOST)


#: Exit codes a process that never ran comes back with: the shell's 127
#: (not found) and 126 (found, not executable), and python's 2 for a script
#: path it could not open. Paired with `_NEVER_RAN` below, because 2 is also
#: argparse's.
_NEVER_RAN_CODES = frozenset({2, 126, 127})
_NEVER_RAN = re.compile(
    r"can't open file|No such file or directory|not found|cannot execute|Permission denied"
)


def _forward_to_sandbox(argv: list, args) -> int:
    """Re-run this whole subcommand inside the shell sandbox.

    `vcs_client` reaches the broker over `CREDENTIAL_PROXY_URL`, and the agent
    pod does not have one. That is deliberate and permanent: the split that
    moved the model's shell into the sandbox gave the gateway the chat relays
    and the sandbox the credential proxy, so that the pod holding the model's
    API keys holds no forge credential. `poll` runs in the agent pod, as a
    subprocess of `github_scan_gate.py`, so it has to cross.

    It crosses once, as the whole subcommand, rather than once per forge call.
    The old arrangement paid an ssh hop per `gh` invocation — a stale sweep, a
    list, and a comment read per managed repository — against a budget
    (`RESOLVER_TIMEOUT_S`) that is spent on the connection as readily as on the
    forge. Crossing once also keeps the ranking, the sanitizer and the JSON
    envelope on one side of the boundary, so a connection that drops mid-poll
    leaves no half-answer to reassemble.

    Nothing is handed across but the argument vector. `poll` reads nothing from
    the agent pod's filesystem and writes nothing to it; the managed repository
    list comes from the ConfigMap, which the sandbox reads through its own
    kubectl exactly as `claim` and `transition` — which have always run there —
    already do.

    The forwarded process cannot forward again. `sandbox_enabled()` reads the
    agent pod's managed Hermes config, and the sandbox image does not carry it.

    The hop is bounded, which it was not when every `gh` call crossed
    separately. See `_forward_timeout` for why the ceiling is the caller's
    arithmetic and not a constant. A hop that hits it is `SANDBOX_UNREACHABLE`,
    the same answer a refused connection gives, because the two mean the same
    thing to the poll: it has not learned that the repositories are quiet. So
    is a hop that lands on an image with no script at the far end -- see the
    exit codes below.
    """
    timeout = _forward_timeout(args)
    try:
        completed = sandbox_exec.run(
            ["python3", SANDBOX_RESOLVER] + list(argv), timeout=timeout
        )
    except subprocess.TimeoutExpired as expired:
        raise sandbox_exec.SandboxUnavailable(
            f"the sandbox did not answer within {timeout}s"
        ) from expired
    if completed.stdout:
        sys.stdout.write(completed.stdout)
    if completed.stderr:
        sys.stderr.write(completed.stderr)
    # A far side that never started is not a verdict about the repositories,
    # and passing its exit code up says it was: the caller reads a non-zero
    # resolver as "the poll ran and refused". The image has shipped without a
    # script this expects before, and the whole tick then looked like an
    # ordinary failure instead of an unreachable sandbox. The shell's own
    # not-found/not-executable codes and python's "can't open file" are the
    # only shapes that mean it -- the resolver's own refusals exit 1, and
    # argparse's 2 carries a different sentence.
    if completed.returncode in _NEVER_RAN_CODES and _NEVER_RAN.search(completed.stderr or ""):
        raise sandbox_exec.SandboxUnavailable(
            f"{SANDBOX_RESOLVER} did not run in the sandbox (exit "
            f"{completed.returncode}): {(completed.stderr or '').strip().splitlines()[-1]}"
        )
    return completed.returncode


def forge(verb: str, payload: dict, repo: str, named: bool = True) -> dict:
    """One broker call against one repository.

    Every forge call in this file that names one repository goes through here
    (`_batch_list` names several), so there is one place that
    knows the repository is named in the payload and one exception type —
    `vcs_client.VcsError` — for a caller to think about. The broker's refusal
    carries a `code` (`FORGE_UNAUTHENTICATED`, `FORGE_NOT_FOUND`,
    `FORGE_RATE_LIMITED`), which is what this script reports upward instead of
    the three hand-rolled reason codes the CLI era needed to tell an expired
    token from a missing binary.

    A walking poll names its job on each call (`FORGE_JOB_ISSUE_POLL`); every
    other caller sends none, as before. `named=False` sends none from a walking
    poll either, for the one write that must follow another (`sweep_stale_issues`).
    """
    if _forge_job and named:
        return vcs_client.call(verb, {**payload, "repository": repo}, job=_forge_job)
    return vcs_client.forge(verb, dict(payload), repository=repo)


# The refusals a forge with no issue tracker, or no labels, gives this script's
# first call, and what `capabilities` then says about it.
UNTRACKED_REFUSALS = frozenset({"FORGE_UNSUPPORTED", "LABELS_UNSUPPORTED"})
TRACKER_VERBS = ("issue-list", "issue-view", "issue-comment", "issue-update")


# `has_no_tracker`'s answers for this process, so the sweep and the poll ask
# `capabilities` once per repository. Only a read answer is kept.
_NO_TRACKER: dict = {}


def has_no_tracker(repo: str) -> bool:
    """True when the forge of `repo` says it has no issue tracker or no labels.

    Asked only after a refusal, so a repository whose forge has both costs
    no extra call. An answer that cannot be read is False, and the refusal is
    then reported as before.
    """
    if repo not in _NO_TRACKER:
        answer = _no_tracker(repo)
        if answer is None:
            return False
        _NO_TRACKER[repo] = answer
    return _NO_TRACKER[repo]


def _no_tracker(repo: str):
    """`has_no_tracker`, with None when `capabilities` could not be read."""
    try:
        answer = forge("capabilities", {}, repo)
    except vcs_client.VcsError:
        return None
    if not answer.get("forge") or answer.get("missing"):
        # A host no forge serves, or one this install has not configured,
        # also answers with no verbs: that stays a refusal.
        return False
    verbs = answer.get("verbs")
    if isinstance(verbs, list) and not all(verb in verbs for verb in TRACKER_VERBS):
        return True
    return answer.get("labels") is False


def ensure_labels_exist(repo: str):
    """Make sure this skill's status and governance labels exist.

    Best effort. A label that cannot be created is not a reason to abandon the
    claim it was about to decorate, and `label-ensure` is idempotent — it
    creates the label or updates it in place — so the next run simply asks
    again. The refusal goes to stderr rather than nowhere: a repository whose
    credential cannot write labels will not accept the claim either, and the
    two failures read the same from the outside without it.
    """
    for name, color, description in STATUS_LABELS:
        try:
            forge(
                "label-ensure",
                {"name": name, "color": color, "description": description},
                repo,
            )
        except vcs_client.VcsError as refusal:
            print(
                f"Warning: could not ensure label {name!r} on {repo}: {refusal}",
                file=sys.stderr,
            )


def sweep_stale_issues(repo: str) -> bool:
    """Escalate investigations that claimed an issue and then went quiet.

    Returns True when a call here was refused for rate limit, so the sweep of
    this repository is not finished; a walking poll comes back to it.

    The claim label is what hides an issue from the poll, so an investigation
    that crashed between claiming and reporting parks its issue indefinitely.
    Past the SLA the label comes off, a human is told why on the issue itself,
    and the next tick can see the issue again.

    Nothing here raises. The sweep runs before the query on every repository
    a poll visits (one the combined request leaves unlisted is covered by the
    stuck-work check, `_stuck_visit`), and a repository this credential cannot read is a fact the
    query is about to establish anyway — with a refusal code attached. Failing
    here would lose the other repositories' polls to it.
    """
    try:
        # The whole window, not a default page: this exists to unstick
        # everything that is stuck, and a stale claim left behind by page two
        # is one the poll stays blind to for as long as page one stays full.
        found = forge(
            "issue-list", {"labels": [IN_PROGRESS], "limit": POLL_WINDOW}, repo
        )
    except vcs_client.VcsError as refusal:
        if refusal.code in UNTRACKED_REFUSALS and has_no_tracker(repo):
            # A forge with no issue tracker has nothing to sweep, and the
            # poll names the repository in `untracked_repos`: not a fault.
            return False
        # Not fatal, as the docstring says -- but not silent either. The poll
        # that follows reports the same refusal by code; this is where the
        # message itself survives, for whoever reads the worker's stderr.
        print(
            f"resolver: stale-issue sweep skipped for {repo}: "
            f"{refusal.code or BROKER_UNREACHABLE}: {refusal}",
            file=sys.stderr,
        )
        return refusal.code == RATE_LIMITED
    return _escalate_stale(repo, found.get("issues") or [])


def _escalate_stale(repo: str, claimed: list) -> bool:
    """Escalate the stale ones of `claimed`, a repository's in-progress issues; `sweep_stale_issues` says what is returned."""
    now = datetime.datetime.now(datetime.timezone.utc)
    stale_msg = (
        "🚨 **Autonomous Investigation Timed Out — Human Escalation Required**\n\n"
        "The Platform Agent previously claimed this issue (`status:in-progress`) but no updates were "
        "recorded within the 2-hour SLA window (stale investigation/crash). Transitioning to human review."
    )

    for issue in claimed:
        updated_str = issue.get("updated")
        if not updated_str:
            continue
        try:
            updated = datetime.datetime.fromisoformat(
                updated_str.replace("Z", "+00:00")
            )
        except ValueError:
            continue
        if (now - updated).total_seconds() <= STALE_AFTER_SECONDS:
            continue
        number = issue.get("number")
        try:
            with _escalating() as begun:
                if not begun:
                    # The run limit has passed, or the walk has ended: this
                    # claim and the ones after it wait for a later run, so no
                    # escalation is begun that the poll's deadline could leave
                    # half done.
                    return False
                # The comment first, then the labels. A reader who finds the
                # escalation label with no explanation beside it has to guess
                # whether a human moved it; the reverse order costs nothing and is
                # recoverable, since the next sweep sees the claim label still on.
                forge("issue-comment", {"number": number, "body": stale_msg}, repo)
                # The label move names no job, so the budget cannot hold it once
                # the comment is on the issue: a comment with the claim label still
                # on would hide the claim for another SLA and then be posted again.
                forge(
                    "issue-update",
                    {
                        "number": number,
                        "labelsAdd": [ESCALATION_NEEDED],
                        "labelsRemove": [IN_PROGRESS],
                    },
                    repo,
                    named=False,
                )
        except vcs_client.VcsError as refusal:
            print(
                f"Warning: could not escalate stale issue #{number} on {repo}: "
                f"{refusal}",
                file=sys.stderr,
            )
            if refusal.code == RATE_LIMITED:
                # The other stale claims of this repository wait with it.
                return True
    return False


@contextlib.contextmanager
def _escalating():
    """Count one escalation as under way from its comment to its label move; yields whether it may begin.

    The limit is read and the escalation counted in one step, under the lock
    the poll lowers the limit and reads the count under (`_end_escalations`),
    so no escalation begins after the poll has found none under way.
    """
    global _escalations_under_way
    with _escalations:
        begun = _escalate_until is None or time.monotonic() < _escalate_until
        if begun:
            _escalations_under_way += 1
    try:
        yield begun
    finally:
        if begun:
            with _escalations:
                _escalations_under_way -= 1
                _escalations.notify_all()


def _end_escalations() -> None:
    """The walk has ended, at its limit or before it: no escalation begins from here on."""
    global _escalate_until
    with _escalations:
        if _escalate_until is not None:
            _escalate_until = min(_escalate_until, time.monotonic())


def _escalations_ended_by(until: float) -> bool:
    """Wait, until the clock time `until` at most, for the escalations under way; whether none is left."""
    with _escalations:
        return _escalations.wait_for(
            lambda: not _escalations_under_way, timeout=max(0.0, until - time.monotonic())
        )


def sanitize_untrusted_text(text: str, max_length: int = 8192) -> str:
    """Sanitizes untrusted external input to neutralize prompt injection attacks."""
    if not text or not isinstance(text, str):
        return ""

    is_truncated = len(text) > max_length
    if is_truncated:
        text = text[:max_length]

    # 1 and 2. Carriage returns, ANSI escape sequences, control, zero-width and bidi
    #    characters out, with the one filter every path to the model shares.
    cleaned = untrusted_text.strip_unsafe(text)

    # 3. Neutralize prompt injection delimiter tags, instruction markers, and fake system headers.
    #    `[/\s]*` on both sides of the name, not just the front: `</untrusted_title>`,
    #    `< /untrusted_title>` and `<untrusted_title/>` are the same trick, and the
    #    self-closing spelling used to walk through and reach the model looking like
    #    a boundary marker from inside the boundary.
    #    One quantifier each side of the name, and `[^>]*` rather than a lazy
    #    `\s+[^>]*?` followed by another `[/\s]*`. Two quantifiers that can both
    #    match the same run of spaces make the failure case cubic: `<system`
    #    followed by 3,200 spaces and no `>` took 11.7 seconds, 8x per doubling,
    #    and the 8,192-character cap above is the only bound on it. Any GitHub
    #    account can put that in an issue body, and `poll` sanitizes the title,
    #    the body and every comment on every tick.
    cleaned = re.sub(
        r"<[/\s]*(system|instruction|prompt|context|admin|untrusted_[a-z0-9_-]+)\b[^>]*>",
        r"[\1_tag_neutralized]",
        cleaned,
        flags=re.IGNORECASE,
    )
    #    `(?<!\`)` is what keeps this linear. Without it a match can start at
    #    every backtick in a run, and each start consumes to the end of the run
    #    and backtracks through it — quadratic, 1,039 ms on the 8,192 backticks
    #    the cap allows. `poll` sanitizes every comment on the issue, so ~291 of
    #    them crossed RESOLVER_TIMEOUT_S; the lookbehind lets only the first
    #    backtick of a run start a match and brings the same input to 0.34 ms.
    #    `[^\S\n]*` rather than `\s*` so a fence cannot be matched to a keyword
    #    on a later line.
    cleaned = re.sub(
        r"(?<!`)`{3,}[^\S\n]*(system|instruction|prompt)\b",
        r"```text",
        cleaned,
        flags=re.IGNORECASE,
    )
    #    Kept in step with `_neutralize_tokens` in
    #    agents/platform/scripts/platform_mcp_server.py. The same framing reaching
    #    the same model by two routes must not be defused on one and passed through
    #    on the other: `<TOOL_CALL>`, `<USER_REQUEST>`, `### Instruction:` and a
    #    counterfeit `[SECURITY NOTICE:` were all neutralized on the pod-diagnostics
    #    path and verbatim on this one.
    cleaned = re.sub(
        r"\[/?INST\]|<<SYS>>|<\|im_start\|>|<\|im_end\|>"
        r"|###\s*(?:system|instruction):"
        r"|</?(?:USER_REQUEST|TOOL_CALL)>"
        r"|(?:===\s*)?\[\s*SECURITY\s+NOTICE\s*:",
        "[instruction_marker_neutralized]",
        cleaned,
        flags=re.IGNORECASE,
    )

    if is_truncated:
        cleaned += f"\n\n[TRUNCATED: Exceeded {max_length} character limit]"

    return cleaned.strip()


def _label_names(issue: dict) -> set[str]:
    """Extracts a normalized lowercased set of label names from an issue dictionary."""
    labels_raw = issue.get("labels") or []
    label_names = set()
    for l in labels_raw:
        if isinstance(l, dict):
            name = l.get("name", "")
        elif isinstance(l, str):
            name = l
        else:
            name = ""
        if name:
            label_names.add(name.lower())
    return label_names


def calculate_issue_priority(issue: dict) -> tuple[int, str]:
    """Calculates multi-factor priority score and priority label for an issue.
    Returns (score, priority_label).
    """
    label_names = _label_names(issue)

    score = 0
    priority_label = "UNLABELLED"

    # Priority / Severity weighting
    if any(
        l in label_names
        for l in [
            "priority:critical",
            "priority:p0",
            "severity:critical",
            "blocker",
        ]
    ):
        score += 1000
        priority_label = "P0"
    elif any(
        l in label_names
        for l in ["priority:high", "priority:p1", "severity:high"]
    ):
        score += 500
        priority_label = "P1"
    elif any(
        l in label_names for l in ["priority:medium", "priority:p2", "bug"]
    ):
        score += 100
        priority_label = "P2"
    elif any(
        l in label_names
        for l in [
            "priority:low",
            "priority:p3",
            "enhancement",
            "documentation",
        ]
    ):
        score += 10
        priority_label = "P3"

    return score, priority_label


def _fetch_comments(repo: str, number) -> tuple[list, bool]:
    """One issue's comments and whether that is all of them, after the ranking.

    Split out of the list query so that query can widen to a hundred issues
    without paying for a field only the selected issue needs.

    `limit` is passed explicitly. Omitting it is not "no ceiling" -- the verb
    validates an absent limit into its own default of 30, which is below what
    the `gh issue view --json comments` call this replaces returned, and the
    comments come oldest first, so the thirty-first is the reporter's newest
    follow-up and exactly the one an investigation wants.

    Returns [] rather than raising when the fetch fails. The comments are
    context for the investigation, not the thing being investigated: an issue
    the agent can still read the title and body of is worth reporting, and a
    poll that died here would take the whole FOUND payload with it.

    A failure is warned about on stderr, though, because the payload cannot
    tell the two apart: `"comments": []` is what an issue with no comments
    looks like too, so an investigation that silently lost the reporter's
    follow-up context would read as a complete one. A page that filled up is
    the same problem one step milder, and the verb reports it
    (`commentsTruncated`) rather than leaving it to be guessed at, so it is
    warned about on stderr and carried on the payload.
    """
    try:
        answer = forge(
            "issue-view",
            {"number": int(number), "comments": True, "limit": POLL_WINDOW},
            repo,
        )
    except (vcs_client.VcsError, ValueError, TypeError) as refusal:
        print(
            f"Warning: could not fetch comments for issue #{number} ({refusal}); "
            "continuing with title and body only.",
            file=sys.stderr,
        )
        return [], False
    truncated = bool(answer.get("commentsTruncated"))
    if truncated:
        print(
            f"Warning: issue #{number} has more than {POLL_WINDOW} comments; "
            "the newest are not in this investigation's context.",
            file=sys.stderr,
        )
    comments = answer.get("comments")
    return (comments if isinstance(comments, list) else []), truncated


def _visit(repo: str, walking: bool) -> tuple:
    """One repository's part of a poll: the stale sweep, then the listing.

    A walking poll asks for both in one listing first, and makes the two calls
    only when that answer is truncated. A repository kept as large takes the
    two calls alone, and the one listing first on its test visit.

    Returns `(kind, value, large)`: the issues listed, the refusal's
    `(code, words)`, or nothing for a repository with no tracker and for one a
    walking poll was refused for rate limit on; and what the visit asks of
    `_large`, which it reads and does not change.
    """
    large = _LARGE_SAME
    if walking and _combined_on:
        known = _combined_answer(repo)
        if known == _COMBINED_QUIET:
            return _VISIT_LISTED, [], large
        if known == _COMBINED_HELD:
            return _VISIT_HELD, None, large
    kept = walking and repo in _large
    testing = kept and _large.get(repo, 0) >= POLL_LARGE_TEST_EVERY - 1
    if walking and (testing or not kept):
        # One listing serves the sweep and the choice, unless it is truncated.
        try:
            found = forge("issue-list", {"state": "open", "limit": POLL_WINDOW, ONE_PAGE_FIELD: True}, repo)
        except vcs_client.VcsError as refusal:
            if refusal.code == RATE_LIMITED or (refusal.code in UNTRACKED_REFUSALS and has_no_tracker(repo)):
                # A rate limit is no answer to the test: the count stays, and the
                # next visit tests. A forge with no tracker is forgotten.
                return _visit_refused(repo, walking, refusal, large)
            # Any other refusal is not the answer: the two calls decide it, as
            # they do in a plain poll, where a refused sweep is passed over.
            found = {}
        issues = found.get("issues") or []
        if found.get("truncated") is False and len(issues) < POLL_WINDOW:
            large = _LARGE_DROP
            # Folded as the forges fold a label filter.
            names = {id(issue): {name.casefold() for name in _label_names(issue)} for issue in issues}
            if _escalate_stale(repo, [issue for issue in issues if IN_PROGRESS.casefold() in names[id(issue)]]):
                return _VISIT_HELD, None, large
            return _VISIT_LISTED, [issue for issue in issues if not names[id(issue)] & SKIP_LABEL_NAMES], large
        # Kept, or tested and still not whole: counted from here, whatever the two calls answer.
        large = _LARGE_RESET

    # Sweep stale issues first, so an investigation that crashed since the
    # last tick releases its issue in time for this one to pick it up.
    limited = sweep_stale_issues(repo)
    if walking and limited:
        return _VISIT_HELD, None, large

    try:
        found = forge(
            "issue-list",
            {
                "state": "open",
                "excludeLabels": SKIP_LABELS,
                "limit": POLL_WINDOW,
            },
            repo,
        )
    except vcs_client.VcsError as refusal:
        return _visit_refused(repo, walking, refusal, large)
    if kept and not testing:
        # Only a visit that listed it with the two calls alone counts towards
        # the test: one of those held, refused or left unfinished leaves the
        # count where it was.
        large = _LARGE_COUNT
    return _VISIT_LISTED, found.get("issues") or [], large


def _visit_refused(repo: str, walking: bool, refusal, large: str) -> tuple:
    """`_visit`'s answer for a listing the broker refused; `large` is what the visit asked of `_large` so far."""
    # Not fatal on its own. `auth status` used to stand in front of
    # this loop because a CLI could not say whether a failed list was a
    # dead credential, a repository that does not exist, or a scope the
    # token was never granted -- all three exited the same way, so the
    # pre-flight guessed at the difference from a second call. The
    # broker answers it directly, in the refusal, which is why there is
    # no pre-flight here any more.
    #
    # A refusal with no code is not the forge's: it is the transport's
    # -- the broker unreachable, its token missing, an answer that was
    # not JSON -- and it gets a code of this side's rather than the
    # broker's word for a forge fault.
    if walking and refusal.code == RATE_LIMITED:
        print(f"resolver: {repo}: {RATE_LIMITED}: left for a later run", file=sys.stderr)
        return _VISIT_HELD, None, large
    if refusal.code in UNTRACKED_REFUSALS and has_no_tracker(repo):
        # Nothing to list, so not large: kept, it would never be counted or
        # tested, and would take the two refused calls on every visit.
        return _VISIT_UNTRACKED, None, _LARGE_DROP
    code = refusal.code or BROKER_UNREACHABLE
    print(f"resolver: {repo}: {code}: {refusal}", file=sys.stderr)
    return _VISIT_REFUSED, (code, str(refusal)), large


def _apply_large(repo: str, answer: tuple) -> tuple:
    """Make the change to `_large` that `_visit` asked for; its `(kind, value)`. In the poll's own thread."""
    kind, value, large = answer
    if large == _LARGE_DROP:
        _large.pop(repo, None)
    elif large == _LARGE_RESET:
        _large[repo] = 0
    elif large == _LARGE_COUNT and repo in _large:
        _large[repo] += 1
    return kind, value


def _visit_together(repos: list, walking: bool, visit_by: float | None = None, visit=None) -> list:
    """`_visit` for each of `repos` at once, answers in the order given.

    With `visit_by`, a clock time, a repository still in flight then is
    answered `_VISIT_UNFINISHED` and its visit is left to end with the process:
    what that visit asks of `_large` is not made. `visit` stands in for
    `_visit`: the stuck-work check hands its own, and a set of repositories
    where this takes one.
    """
    visit = visit or _visit
    if visit_by is None:
        if len(repos) == 1:
            return [_apply_large(repos[0], visit(repos[0], walking))]
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(repos)) as pool:
            visits = list(pool.map(lambda repo: visit(repo, walking), repos))
        return [_apply_large(repo, visit) for repo, visit in zip(repos, visits)]

    answers: list = [None] * len(repos)
    faults: list = [None] * len(repos)
    ended = [threading.Event() for _ in repos]

    def run(index: int, repo: str) -> None:
        try:
            answers[index] = visit(repo, walking)
        except BaseException as fault:  # noqa: BLE001 -- raised again below, in the poll's own thread
            faults[index] = fault
        finally:
            ended[index].set()
            _visit_ended()

    global _visits_under_way
    for index, repo in enumerate(repos):
        with _visits:
            _visits_under_way += 1
        # Daemon threads: one the deadline leaves behind must not hold the answer back at exit.
        threading.Thread(target=run, args=(index, repo), daemon=True).start()
    together = []
    for index in range(len(repos)):
        if not ended[index].wait(max(0.0, visit_by - time.monotonic())):
            together.append((_VISIT_UNFINISHED, None))
            continue
        if faults[index] is not None:
            raise faults[index]
        together.append(_apply_large(repos[index], answers[index]))
    return together


def _visit_ended() -> None:
    """One visit of a poll with a deadline has ended; the last one after the answer ends the poll's naming."""
    global _visits_under_way
    with _visits:
        _visits_under_way -= 1
        if _poll_answered and not _visits_under_way:
            _end_poll_naming()


def _end_poll_naming() -> None:
    global _forge_job, _escalate_until
    _forge_job = ""
    _escalate_until = None


def _leave(code: int) -> None:
    """End the process with `code` here when a poll's deadline left visits running.

    Such a visit's thread may be writing to stderr, and an interpreter that
    shuts down under it can abort (SIGABRT, exit 134) where the poll's own
    exit code belongs. The answer is printed by now, so stdout is flushed and
    the process ends without that shutdown. Stderr is not flushed: it is
    written a line at a time, and its lock may be the one such a thread holds.
    With no visit left, or a stdout that cannot be flushed, this returns and
    the process ends as any other does.
    """
    with _visits:
        if not _visits_under_way:
            return
    try:
        sys.stdout.flush()
    except (OSError, ValueError):
        return
    os._exit(code)


def _forge_key(repo: str) -> str:
    """The forge a repository is on, as far as its name says: its host, or the empty string for a name with none.

    One key is never two forges: a name with no host is GitHub's wherever the
    install has more than one forge (`gitops_workspace.get_managed_repos`). A
    request of the combined verb names repositories of one key, so its refusal
    is that forge's.
    """
    segments = repo.casefold().split(REPO_NAME_SEPARATOR)
    return segments[0] if len(segments) > BARE_NAME_SEGMENTS else ""


def _combined_begin(repos: list, on: bool) -> None:
    """Start a poll's run with nothing known from the combined request; `on` is whether this run asks it."""
    global _combined_on
    with _combined_lock:
        _combined_on = on
        # Cut once, here, and not by whichever visit comes first: the visits
        # of one set run at once, and a request cut from the asking repository
        # onwards would hold different names, and the run send more requests,
        # with the order its threads happened to start in.
        _combined_sets.clear()
        by_key: dict = {}
        for name in sorted(set(repos)) if on else []:
            names = by_key.get(_forge_key(name))
            if names is None or len(names) >= POLL_BATCH_REPOS:
                names = by_key[_forge_key(name)] = []
            names.append(name)
            _combined_sets[name] = names
        _combined_answers.clear()
        _combined_held.clear()
        _combined_off.clear()
        _combined_refused.clear()
        _combined_locks.clear()
    _stuck_ended.clear()


def _batch_list(shape: str, names: list, fields: dict) -> list | None:
    """Ask the combined request `shape` of `names`, repositories of one forge: one entry each, in order.

    None when the request was refused for rate limit: that forge is asked
    nothing more in this run. An empty list when it was refused for any other
    reason, or the answer is not one entry for each name: the caller reads
    these repositories one by one, and so does the rest of the run on that
    forge. So does it after an answer in which no repository was combined (the
    forge has no combined request) or that a broker from before `combined` gave;
    the entries of that answer are still the forge's and are returned.
    """
    key = _forge_key(names[0])
    try:
        answer = vcs_client.call(
            BATCH_VERB,
            {
                BATCH_REPOSITORIES_FIELD: list(names),
                BATCH_SHAPE_FIELD: shape,
                BATCH_COMBINED_FIELD: BATCH_COMBINED_ONLY,
                **fields,
            },
            job=_forge_job,
        )
    except vcs_client.VcsError as refusal:
        if refusal.code == RATE_LIMITED:
            _combined_held.add(key)
            print(f"resolver: {BATCH_VERB} {shape}: {RATE_LIMITED}: left for a later run", file=sys.stderr)
            return None
        _combined_refused.add(key)
        _combined_off.add(key)
        print(
            f"resolver: {BATCH_VERB} {shape}: {refusal.code or BROKER_UNREACHABLE}: {refusal}; "
            "listing each repository in this run",
            file=sys.stderr,
        )
        return []
    entries = answer.get(BATCH_REPOSITORIES_FIELD) if isinstance(answer, dict) else None
    if not isinstance(entries, list) or len(entries) != len(names) or not all(isinstance(entry, dict) for entry in entries):
        _combined_refused.add(key)
        _combined_off.add(key)
        return []
    if answer.get(BATCH_COMBINED_FIELD) != BATCH_COMBINED_ONLY or all(
        entry.get(BATCH_COMBINED_FIELD) is False for entry in entries
    ):
        _combined_off.add(key)
    return entries


def _combined_answer(repo: str) -> str:
    """What the combined request says of `repo` in this run; it is asked at most once of a repository.

    A repository with no answer yet is asked together with the others of its
    set: the sorted names of a forge, cut into sets of `POLL_BATCH_REPOS` when
    the run began (`_combined_begin`). So which names share a request, and how
    many requests a run sends, do not depend on which visit asks first. One
    request is in flight on a forge at a time: the visits of one set wait here
    for the answer they share. Once a rate limit has answered for the forge, a repository an
    earlier request found work in is held too: its listing is not asked.
    """
    key = _forge_key(repo)
    with _combined_lock:
        forge_lock = _combined_locks.setdefault(key, threading.Lock())
    with forge_lock:
        known = _combined_answers.get(repo)
        if known == _COMBINED_QUIET:
            return known
        if key in _combined_held:
            return _COMBINED_HELD
        if known is not None:
            return known
        if key in _combined_off:
            return _COMBINED_VISIT
        names = list(_combined_sets.get(repo) or [repo])
        entries = _batch_list(
            BATCH_UNLABELLED, names, {BATCH_EXCLUDE_LABELS_FIELD: SKIP_LABELS, BATCH_ROWS_FIELD: POLL_BATCH_ROWS}
        )
        if entries is None:
            return _COMBINED_HELD
        for name, entry in zip(names, entries):
            # Only a whole answer with no row is a repository with nothing to
            # pick up. One the forge has no answer for takes the visit, whose
            # refusal names it as before.
            quiet = entry.get(BATCH_ISSUES_FIELD) == [] and entry.get(BATCH_COMPLETE_FIELD) is True
            _combined_answers[name] = _COMBINED_QUIET if quiet else _COMBINED_VISIT
        return _combined_answers.get(repo, _COMBINED_VISIT)


def _stuck_visit(names: tuple, walking: bool) -> tuple:
    """The stuck-work check of `names`, repositories of one forge: escalate their stale claims.

    The combined request asks each for its open issues carrying the
    in-progress label. A whole answer is swept as it stands; a repository that
    may hold more takes the swept listing. Answers as `_visit` does:
    `_VISIT_HELD` when a rate limit answered, `_VISIT_LISTED` otherwise, also
    for a forge with no combined request, where every visit sweeps as it
    always has. A forge that refused the request for another reason has each
    of these repositories swept by its own listing here: the walk lists that
    forge one by one in this run and may not reach them.
    """
    held = (_VISIT_HELD, None, _LARGE_SAME)
    key = _forge_key(names[0])
    if key in _combined_held:
        return held
    entries: list = []
    if key not in _combined_off:
        found = _batch_list(BATCH_LABELLED, list(names), {BATCH_LABEL_FIELD: IN_PROGRESS, BATCH_ROWS_FIELD: POLL_STUCK_ROWS})
        if found is None:
            return held
        entries = found
    if not entries and key in _combined_refused:
        entries = [{} for _ in names]
    for repo, entry in zip(names, entries):
        if _stuck_ended.is_set():
            break
        claimed = entry.get(BATCH_ISSUES_FIELD)
        if not entry:
            limited = sweep_stale_issues(repo)
        elif not isinstance(claimed, list) or not claimed:
            continue
        elif entry.get(BATCH_COMPLETE_FIELD) is True:
            limited = _escalate_stale(repo, claimed)
        else:
            limited = sweep_stale_issues(repo)
        if limited:
            _combined_held.add(key)
            return held
    return _VISIT_LISTED, None, _LARGE_SAME


def _stuck_pass(repos: list, after: str, run_seconds: int | None, began: float) -> dict:
    """One run's part of a stuck-work check: where it got, and whether it reached the end of the list.

    The check goes through the sorted list once, from the repository after
    `after`, `POLL_REPOS_AT_A_TIME` requests at a time, for
    `POLL_STUCK_RUN_SHARE` of the run's limit. It stops in front of the first
    set of repositories a rate limit answered for or whose request did not
    end, and the next run goes on from there.
    """
    ordered = sorted(set(repos))
    ordered = ordered[bisect.bisect_right(ordered, after) :] if after else ordered
    by_key: dict = {}
    sets: list = []
    for name in ordered:
        names = by_key.get(_forge_key(name))
        if names is None or len(names) >= POLL_BATCH_REPOS:
            names = by_key[_forge_key(name)] = []
            sets.append(names)
        names.append(name)
    stop_at = began + run_seconds * POLL_STUCK_RUN_SHARE if run_seconds else None
    done = 0
    while done < len(sets):
        if stop_at is not None and time.monotonic() >= stop_at:
            break
        together = [tuple(names) for names in sets[done : done + POLL_REPOS_AT_A_TIME]]
        wait_by = stop_at + POLL_VISIT_GRACE_SECONDS if stop_at is not None else None
        answered = 0
        for kind, _ in _visit_together(together, True, wait_by, _stuck_visit):
            if kind != _VISIT_LISTED:
                break
            answered += 1
        done += answered
        if answered < len(together):
            break
    _stuck_ended.set()
    if done >= len(sets):
        return {STUCK_DONE_FIELD: True}
    # The sets are in the order of their first names, and each holds names
    # later than that: the place kept is the last name before the first set
    # not done, so no repository of a set not done is passed.
    first = sets[done][0]
    before = [name for name in ordered if name < first]
    return {STUCK_DONE_FIELD: False, STUCK_AFTER_FIELD: before[-1] if before else after}


def _quota_of(repo: str) -> str:
    """The quota a repository's calls are counted against, as far as its name says.

    The budget keeps one quota for each owner on GitHub, on github.com and on
    a GitHub Enterprise Server host alike, and one for a whole host elsewhere
    (`Forge.quota_scope`), and the name does not say which forge a host is. So
    this never joins two quotas the budget keeps apart: a name with a host is
    keyed by its host and its first segment, a bare `owner/name` by its owner,
    casefolded as the budget does. Where the budget keeps one quota for the
    host, each of its first segments is left behind on its own, at one refused
    call each.
    """
    segments = repo.casefold().split(REPO_NAME_SEPARATOR)
    if len(segments) > BARE_NAME_SEGMENTS:
        return REPO_NAME_SEPARATOR.join(segments[:BARE_NAME_SEGMENTS])
    return segments[0]


def _saved_name(value: object) -> str:
    """`value` when it could be a name this poll saved, else the empty string."""
    if isinstance(value, str) and 0 < len(value) <= POLL_NAME_MAX_CHARS and value.isprintable():
        return value
    return ""


def _saved_behind(text: object, quotas: set) -> dict:
    """The quotas left behind that a run was handed: quota -> `[at, to]`.

    `at` is the repository to continue at and `to` the last one the walk had
    still to visit when the quota was left behind. Anything that is not such a
    record is no record. A quota no managed repository is on any more is dropped.
    """
    try:
        record = json.loads(text) if isinstance(text, str) and text else {}
    except ValueError:
        return {}
    if not isinstance(record, dict):
        return {}
    behind: dict = {}
    for quota in sorted(key for key in record if isinstance(key, str)):
        place = record[quota]
        if not isinstance(place, list) or len(place) != WALK_PLACE_NAMES:
            continue
        at, to = _saved_name(place[0]), _saved_name(place[1])
        if quota in quotas and at and to and len(behind) < POLL_BEHIND_MOST:
            behind[quota] = [at, to]
    return behind


def _saved_unfinished(text: object) -> list:
    """The repositories the last run left unfinished, as a run was handed them; anything else is none."""
    try:
        record = json.loads(text) if isinstance(text, str) and text else []
    except ValueError:
        return []
    if not isinstance(record, list):
        return []
    return [name for name in record if _saved_name(name)][:POLL_UNFINISHED_MOST]


def _saved_large(text: object) -> dict:
    """The repositories kept as large that a run was handed: name -> visits since it was kept or last tested.

    A bare list of names is each at no visits, and so is a count that is not
    one this poll could have reported. Anything else is none.
    """
    try:
        record = json.loads(text) if isinstance(text, str) and text else {}
    except ValueError:
        return {}
    if isinstance(record, list):
        record = {name: 0 for name in record if _saved_name(name)}
    if not isinstance(record, dict):
        return {}
    large: dict = {}
    for name in [key for key in record if _saved_name(key)][:POLL_LARGE_MOST]:
        visits = record[name]
        counted = isinstance(visits, int) and not isinstance(visits, bool) and 0 <= visits < POLL_LARGE_TEST_EVERY
        large[name] = visits if counted else 0
    return large


def _walk_order(repos: list, after: str) -> list:
    """The repositories a walking poll visits, in order: sorted, starting after `after`.

    The sort is what gives a name that has left the list a place: the walk
    continues with the next name in order. Past the last name it starts again
    at the first.
    """
    ordered = sorted(set(repos))
    start = bisect.bisect_right(ordered, after) if after else 0
    if start >= len(ordered):
        start = 0
    return ordered[start:] + ordered[:start]


class _Walk:
    """One run of a walking poll: which repositories it visits, and where the next run continues.

    The walk has one position in the sorted list. A quota that answers with a
    rate limit is left behind: the walk passes its repositories, and the ones
    the walk had still to visit, from the refused one round to where that run
    began, are kept as the quota's own place. Each run starts with the quotas
    left behind, one repository at a time until one finishes, so a small
    allowance is not spent on five visits that all stop half way. A quota that
    finishes its place is in the walk again.

    The quotas left behind have `POLL_BEHIND_RUN_SHARE` of the run's limit
    before the walk goes on, and the time the walk leaves over after it. They
    take turns: a run in which a rate limit answered for one of them names the
    quota after the first that got an answer (`turn`), and the next run starts
    with that one: on a forge with one quota for the whole host the first of
    them would spend the allowance in every run otherwise. A run that only time
    stopped among them names the quota after the last one it went on with.

    One set of visits is waited for `POLL_VISIT_WAIT_SHARE` of the run's limit.
    A repository still in flight then is left unfinished: the position, or its
    quota's place, stays at it, its quota is not visited again in this run, and
    the run goes on with the other quotas. Where it is the position that stays,
    it does not move again in that run, so the next one visits what this one
    went on to a second time; where it is a quota's place, the position goes on
    moving.
    The run reports it (`unfinished`), and a run that is handed it and leaves
    it unfinished again passes it, when the position or the quota's place moves
    beyond it in that run; where neither does, it stays handed on. A visit the
    run's end cut short of that wait is neither reported nor passed.
    """

    def __init__(
        self,
        repos: list,
        after: str,
        behind: object,
        run_seconds: int | None,
        began: float,
        turn: str = "",
        unfinished: object = "",
    ):
        self.after = after
        self.turn = turn
        # The quota left behind this run served last, and whether time stopped it among them.
        self.served = ""
        self.behind_cut = False
        # The quota left behind that got an answer first in this run, and whether
        # a rate limit answered for one of them while it was being gone on with.
        self.behind_answered = ""
        self.behind_held = False
        self.order = _walk_order(repos, after)
        self.behind = _saved_behind(behind, {_quota_of(repo) for repo in self.order})
        # Where this run's walk ends if nothing stops it: the last repository of the round.
        self.round_end = self.order[-1] if self.order else ""
        self.began = began
        self.run_seconds = run_seconds
        self.visit_by = began + run_seconds + POLL_VISIT_GRACE_SECONDS if run_seconds else None
        self.answer_by = began + run_seconds + POLL_ANSWER_GRACE_SECONDS if run_seconds else None
        self.finished = 0
        self.answered = 0
        self.out_of_time = False
        self.held_at = ""
        # The quotas a rate limit answered for in this run.
        self.held: set = set()
        # The repositories that answered in this run: none is visited twice in it.
        self.seen: set = set()
        self.visited = False
        # The repositories the last run left unfinished, the ones this run left
        # so, their quotas, the ones it passed, and every one it started a visit of.
        listed = set(self.order)
        self.handed = [name for name in _saved_unfinished(unfinished) if name in listed]
        self.unfinished: list = []
        # The ones the run's end cut short of the whole wait: not reported, and
        # a handed one among them stays handed.
        self.cut: set = set()
        self.stuck: set = set()
        self.passed: list = []
        # The handed ones left unfinished again that neither the position nor a
        # quota's place moved beyond, and the handed ones a rate limit answered
        # for: not named, and handed on as they were, so the next whole wait for
        # one is still its second.
        self.kept: set = set()
        self.started: set = set()

    def _late(self, share: float = POLL_WHOLE_RUN_SHARE) -> bool:
        """Whether `share` of the run limit has passed. A run always makes its first visits."""
        if not self.visited or not self.run_seconds:
            return False
        return time.monotonic() - self.began >= self.run_seconds * share

    def _behind_late(self, share: float) -> bool:
        """Whether the quotas left behind are out of their time, noting that it stopped them."""
        if not self.out_of_time and not self._late(share):
            return False
        self.behind_cut = True
        self.out_of_time = self.out_of_time or self._late()
        return True

    def _visits(self, names: list, take) -> list:
        """Visit `names` together and hand each answered one to `take`; the kinds, in order."""
        self.visited = True
        self.started.update(names)
        wait_by = self.visit_by
        whole = True
        if wait_by is not None:
            bound = time.monotonic() + self.run_seconds * POLL_VISIT_WAIT_SHARE
            # Whether the set is waited for the whole bound, or the run's end comes first.
            whole = bound <= wait_by
            wait_by = min(wait_by, bound)
        kinds = []
        for repo, (kind, value) in zip(names, _visit_together(names, True, wait_by)):
            if kind == _VISIT_UNFINISHED and not whole:
                self.cut.add(repo)
            elif kind == _VISIT_UNFINISHED and repo in self.handed:
                # Left unfinished by the last run too: passed until the next round.
                kind = _VISIT_PASSED
                self.passed.append(repo)
            kinds.append(kind)
            if kind == _VISIT_PASSED:
                continue
            if kind == _VISIT_UNFINISHED:
                if repo not in self.cut:
                    self.unfinished.append(repo)
                self.stuck.add(_quota_of(repo))
                self.out_of_time = self.out_of_time or self._late()
            elif kind == _VISIT_HELD:
                self.held.add(_quota_of(repo))
                self.held_at = self.held_at or repo
                if repo in self.handed:
                    self.kept.add(repo)
            else:
                self.answered += 1
                self.seen.add(repo)
                take(repo, kind, value)
        return kinds

    def _keep(self, repo: str) -> None:
        """Take back the passing of `repo`: this run does not move beyond it, so it stays handed on."""
        if repo in self.passed:
            self.passed.remove(repo)
            self.kept.add(repo)

    def run(self, take) -> None:
        self._run(take)
        for repo in self.passed:
            print(
                f"resolver: {repo}: its visit did not end in two runs in a row; "
                "passed until the walk comes round to it again",
                file=sys.stderr,
            )

    def _run(self, take) -> None:
        quotas = sorted(self.behind)
        start = bisect.bisect_left(quotas, self.turn) if self.turn else 0
        turns = quotas[start:] + quotas[:start]
        self._continue_behind_quotas(turns, take, POLL_BEHIND_RUN_SHARE)
        if not self.out_of_time:
            self._continue_walk(take)
        if not self.out_of_time and self.served:
            # What the walk left of the run goes to the quotas left behind that
            # have not refused in it, from the one their share stopped at.
            start = turns.index(self.served)
            self._continue_behind_quotas(turns[start:] + turns[:start], take, POLL_WHOLE_RUN_SHARE)

    def _continue_behind_quotas(self, quotas: list, take, share: float) -> None:
        """Go on with each of `quotas` still left behind that has not refused in this run, in turn."""
        for quota in quotas:
            if quota not in self.behind or quota in self.held or quota in self.stuck:
                continue
            if self._behind_late(share):
                return
            self.served = quota
            self._continue_behind(quota, take, share)
        if self.out_of_time:
            self.behind_cut = True

    def _turn(self) -> str:
        """The quota left behind the next run starts with, when time or a rate limit stopped this one among several."""
        quotas = sorted(self.behind)
        if len(quotas) <= 1:
            return ""
        if self.behind_held and self.behind_answered:
            # It may have spent an allowance the others draw on too: the one after it goes
            # first next. This comes before the rule for time, whose last quota served
            # may be one the rate limit only refused.
            return quotas[bisect.bisect_right(quotas, self.behind_answered) % len(quotas)]
        if self.behind_cut and self.served:
            return quotas[bisect.bisect_right(quotas, self.served) % len(quotas)]
        if not self.behind_held:
            return ""
        # None of them got an answer: the turn stays whose it was.
        return quotas[bisect.bisect_left(quotas, self.turn) % len(quotas)] if self.turn else ""

    def _continue_behind(self, quota: str, take, share: float) -> None:
        """Go on with a quota left behind, from the repository it stopped at to the end of its place."""
        at, to = self.behind[quota]
        ordered = sorted(self.order)
        start = bisect.bisect_left(ordered, at)
        names = [
            repo
            for repo in ordered[start:] + ordered[:start]
            if _quota_of(repo) == quota and ((at <= repo <= to) if at <= to else (repo >= at or repo <= to))
        ]
        width = 1
        index = 0
        while index < len(names):
            if self._behind_late(share):
                break
            together = names[index : index + width]
            answered = self.answered
            kinds = self._visits(together, take)
            if self.answered > answered and not self.behind_answered:
                self.behind_answered = quota
            self.behind_held = self.behind_held or _VISIT_HELD in kinds
            done = 0
            for kind in kinds:
                if kind in (_VISIT_HELD, _VISIT_UNFINISHED):
                    break
                done += 1
            self.finished += done
            index += done
            # The place stops in front of these: one passed among them is not passed by this run.
            for repo in together[done:]:
                self._keep(repo)
            if done < len(together):
                break
            width = POLL_REPOS_AT_A_TIME
        if index < len(names):
            self.behind[quota] = [names[index], to]
        else:
            del self.behind[quota]

    def _continue_walk(self, take) -> None:
        """Go on from the position, past the quotas left behind, once round at most."""
        # A quota still left behind is passed; one whose place this run finished is
        # in the walk again, and the repositories of it this run already got an
        # answer from are passed as finished, not visited a second time.
        skipped = set(self.behind) | self.held
        earlier = frozenset(self.seen) | frozenset(self.passed)
        # Once a repository is left unfinished the position stays before it: the
        # walk goes on past its quota, and the next run starts at it again.
        stayed = False
        # The first repository of each quota this run's walk left unfinished: a
        # place the quota is given later in the same set starts there.
        left: dict = {}
        index = 0
        while index < len(self.order):
            if self.out_of_time or self._late():
                self.out_of_time = True
                return
            together = []
            reach = index
            while reach < len(self.order) and len(together) < POLL_REPOS_AT_A_TIME:
                if self.order[reach] not in earlier and _quota_of(self.order[reach]) not in skipped:
                    together.append(self.order[reach])
                reach += 1
            if not together:
                if not stayed:
                    self.after = self.order[reach - 1]
                return
            kinds = dict(zip(together, self._visits(together, take)))
            reached = self.order[index:reach]
            for place, repo in enumerate(reached):
                quota = _quota_of(repo)
                kind = kinds.get(repo)
                if repo in earlier:
                    self.after = repo if not stayed else self.after
                    continue
                if kind == _VISIT_UNFINISHED:
                    stayed = True
                    skipped.add(quota)
                    left.setdefault(quota, repo)
                    continue
                if kind == _VISIT_PASSED and (stayed or quota in self.behind):
                    # The position stays in front of it, or its quota's place holds it still.
                    self._keep(repo)
                    if stayed:
                        continue
                if kind == _VISIT_HELD and quota not in self.behind:
                    if len(self.behind) >= POLL_BEHIND_MOST:
                        # No place left to keep: the walk waits here for this quota.
                        for later in reached[place + 1 :]:
                            if kinds.get(later) == _VISIT_PASSED:
                                self._keep(later)
                        return
                    self.behind[quota] = [left.get(quota, repo), self.round_end]
                if quota in self.behind or quota in skipped:
                    # Left behind, from the refused repository on: the walk passes it.
                    skipped.add(quota)
                    self.after = repo if not stayed else self.after
                    continue
                self.finished += 1
                self.after = repo if not stayed else self.after
            index = reach

    def _unfinished(self) -> list:
        """What the next run is handed: this run's unfinished, and the handed ones it did not come to or kept."""
        waiting = [
            name for name in self.handed if name not in self.started or name in self.cut or name in self.kept
        ]
        return (self.unfinished + waiting)[:POLL_UNFINISHED_MOST]

    def report(self) -> dict:
        turn = self._turn()
        return {
            # Only when there is one, so a run with no turn to keep reports what it always did.
            **({WALK_TURN_FIELD: turn} if turn else {}),
            # Only when there are some, for the same reason.
            **({WALK_UNFINISHED_FIELD: self._unfinished()} if self._unfinished() else {}),
            WALK_AFTER_FIELD: self.after,
            WALK_BEHIND_FIELD: dict(sorted(self.behind.items())),
            WALK_FINISHED_FIELD: self.finished,
            WALK_SEEN_FIELD: self.answered,
            WALK_OF_FIELD: len(self.order),
            WALK_STOPPED_FIELD: (
                WALK_STOPPED_BY_TIME
                if self.out_of_time or self.unfinished
                else (WALK_STOPPED_BY_HOLD if self.held_at else "")
            ),
            WALK_HELD_AT_FIELD: self.held_at,
        }


def handle_poll(args):
    """`poll`: a walking one names its job to the broker for as long as it runs."""
    global _forge_job, _escalate_until, _poll_answered
    walking = bool(getattr(args, "walk", False))
    # The run limit counts from here, the read of the repository list included.
    began = time.monotonic()
    run_seconds = _run_limit(args)
    with _visits:
        _poll_answered = False
        _forge_job = FORGE_JOB_ISSUE_POLL if walking else ""
        _escalate_until = began + run_seconds if run_seconds else None
    try:
        _poll(args, walking, began)
    finally:
        with _visits:
            _poll_answered = True
            # A visit the deadline left is still the poll's: the last one to end clears these.
            if not _visits_under_way:
                _end_poll_naming()


def _poll(args, walking: bool, began: float) -> None:
    try:
        repos = get_managed_repos()
    except Exception as e:
        refuse("CONFIGMAP_READ_FAILED", str(e))

    repos = [r for r in repos if is_valid_repo_slug(r)]
    if not repos:
        print(json.dumps({"status": "NOT_CONFIGURED"}))
        return

    all_issues = []
    # Repository -> the broker's refusal code. Keyed by code rather than
    # counted, because the codes are what tell an install whose credential the
    # forge has stopped accepting from an install pointed at a repository that
    # does not exist, and those two faults belong to different people.
    refusals: dict = {}
    # Repositories whose forge has no issue tracker, or no labels to claim an
    # issue with (Bitbucket). Not refusals: there is nothing to poll there.
    untracked: list = []
    # Repository -> the refusal's own words. The code is what the rules branch
    # on; the message is what names the broker and the errno when there is no
    # code, and throwing it away left "every managed repository refused the
    # listing" as the whole of what an operator got for a broker restart.
    errors: dict = {}

    def take(repo: str, kind: str, value) -> None:
        if kind == _VISIT_UNTRACKED:
            untracked.append(repo)
        elif kind == _VISIT_REFUSED:
            refusals[repo], errors[repo] = value
        else:
            for issue in value:
                issue["_repo"] = repo
                all_issues.append(issue)

    # A walking poll (the gate's) starts after the repository its last run
    # finished, names its job to the broker, and stops at its run limit; a
    # rate-limit answer leaves that quota's repositories for a later run. Any
    # other poll visits the whole list in the order it is declared.
    walk = None
    _large.clear()
    # Only a walking poll the gate asked it of takes the combined request, and
    # only such a run makes the stuck-work check, before the walk.
    combined = walking and bool(getattr(args, "combined", False))
    _combined_begin(repos, combined)
    stuck = None
    if combined and getattr(args, "stuck", False):
        stuck = _stuck_pass(repos, _saved_name(getattr(args, "stuck_after", "")), _run_limit(args), began)
    if walking:
        managed = set(repos)
        _large.update(
            (name, visits) for name, visits in _saved_large(getattr(args, "large", "")).items() if name in managed
        )
        walk = _Walk(
            repos,
            _saved_name(getattr(args, "after", "")),
            getattr(args, "behind", ""),
            _run_limit(args),
            began,
            _saved_name(getattr(args, "turn", "")),
            getattr(args, "unfinished", ""),
        )
        walk.run(take)
        answered = walk.answered
        # A visit the walk left unfinished starts no escalation from here on.
        _end_escalations()
        if walk.answer_by is not None and not _escalations_ended_by(walk.answer_by):
            print(
                "Warning: a stale claim's escalation was still under way at the poll's limit",
                file=sys.stderr,
            )
    else:
        for index in range(0, len(repos), POLL_REPOS_AT_A_TIME):
            together = repos[index : index + POLL_REPOS_AT_A_TIME]
            for repo, (kind, value) in zip(together, _visit_together(together, False)):
                take(repo, kind, value)
        answered = len(repos)

    # A repository the walk passed because its visit did not end in two runs
    # in a row is named with the refused ones.
    passed = set(walk.passed) if walk is not None else set()
    unreachable_repos = [repo for repo in repos if repo in refusals or repo in passed]

    # Only when there are some, so the answer for a forge with a tracker is
    # exactly what it was.
    extra = {"untracked_repos": untracked} if untracked else {}
    if walk is not None:
        # For the gate alone: where the next run continues, and why this one
        # stopped short of the whole list, if it did.
        extra[WALK_FIELD] = walk.report()
        large = dict(sorted(_large.items())[:POLL_LARGE_MOST])
        if large:
            # Only when there are some, as the walk reports its own.
            extra[WALK_FIELD][WALK_LARGE_FIELD] = large
        # In every walking run, so the gate learns that this resolver takes
        # `WALK_COMBINED_FLAG`: 0 in a run that was not handed it.
        extra[WALK_FIELD][WALK_COMBINED_FIELD] = sum(
            1 for answer in list(_combined_answers.values()) if answer == _COMBINED_QUIET
        )
        if stuck is not None:
            extra[WALK_FIELD][WALK_STUCK_FIELD] = stuck

    _answer_poll(
        repos,
        all_issues,
        refusals,
        untracked,
        errors,
        unreachable_repos,
        answered,
        extra,
        held=bool(walk is not None and walk.held_at),
        walking=walk is not None,
        managed=len(walk.order) if walk is not None else None,
        every_name=walk is not None
        or bool(getattr(args, "all_repositories", False))
        or len(repos) <= FULL_LIST_MOST,
    )


def _counted(forms: tuple, count: int) -> str:
    """`forms` is the wording for one, then for any other count."""
    return forms[0 if count == 1 else 1].format(count=count)


def _quiet_counted(extra: dict, answered: int, attention: set, found: bool = False) -> dict:
    """`extra` for a long list: the repositories the answer does not name, counted.

    `attention` is every repository the answer names because something is to
    be done about it. With no issue waiting, all the others the poll reached
    are quiet: listed with nothing to pick up, or on a forge with no issue
    tracker or no labels. In the answer that `found` an issue the others only
    answered: the poll names one issue, and other repositories may hold more,
    so they are counted as not named and never as quiet. Either way
    `untracked_repos` gives way to its count.
    """
    counted = {key: value for key, value in extra.items() if key != UNTRACKED_REPOS_FIELD}
    untracked = len(set(extra.get(UNTRACKED_REPOS_FIELD) or ()) - attention)
    rest = max(answered - len(attention), 0)
    if found:
        words = [SUMMARY_TOTALS.format(checked=answered, attention=_counted(SUMMARY_FOUND_NAMED, len(attention)))]
        if rest:
            words.append(_counted(SUMMARY_FOUND_REST, rest))
        if untracked:
            words += [_counted(SUMMARY_UNTRACKED, untracked), SUMMARY_FOUND_FLAG]
    else:
        totals = SUMMARY_TOTALS.format(checked=answered, attention=_counted(SUMMARY_ATTENTION, len(attention)))
        words = [totals, _counted(SUMMARY_QUIET, rest)]
        if untracked:
            words.append(_counted(SUMMARY_UNTRACKED, untracked))
        words.append(SUMMARY_NAMES)
    counted[REPOSITORY_SUMMARY_FIELD] = {
        "checked": answered,
        "need_attention": len(attention),
        ("not_named" if found else "quiet"): rest,
        "untracked": untracked,
        "line": SUMMARY_JOIN.join(words),
    }
    return counted


def _all_refused_words(messages: set, untracked: bool, answered: int, managed: int) -> str:
    """The fault's sentence when every repository a poll reached refused.

    One message when every repository said the same thing, the generic line
    otherwise. A run that reached fewer repositories than are managed says how
    many in either case: it cannot speak for the ones it did not reach.
    """
    partial = answered < managed
    if len(messages) == 1:
        (message,) = messages
        if partial:
            return REACHED_OF_MANAGED.format(message=message.rstrip(MESSAGE_END), reached=answered, managed=managed)
        return message
    if partial:
        form = ALL_REACHED_TRACKED_REFUSED if untracked else ALL_REACHED_REFUSED
        return form.format(reached=answered, managed=managed)
    return ALL_TRACKED_REFUSED if untracked else ALL_REFUSED


def _answer_poll(
    repos,
    all_issues,
    refusals,
    untracked,
    errors,
    unreachable_repos,
    answered,
    extra,
    held=False,
    walking=False,
    managed=None,
    every_name=True,
) -> None:
    """Print a poll's answer: the best issue it saw, or why there is none.

    `answered` is how many repositories this run got an answer from: all of
    them for a poll that visits the whole list, fewer for a walking poll that
    stopped part of the way, and `managed` is how many there are to reach
    (the list's length when not given; a walking poll counts each repository
    once). `held` is whether a rate-limit answer kept this
    run from a repository: such a run is the budget at work and is never the
    fault answer, whatever the repositories it did reach said. A `walking`
    poll answers without the chosen issue's comments: the gate, its only
    caller, does not read them. Without `every_name` (a plain poll over more
    than `FULL_LIST_MOST` repositories) the quiet repositories are counted
    and not named; every repository that needs attention is still named.
    """
    if managed is None:
        managed = len(repos)
    if not all_issues:
        if not every_name:
            extra = _quiet_counted(extra, answered, set(unreachable_repos))
        if refusals and len(refusals) + len(untracked) == answered and not held:
            # Every repository this run reached that has an issue tracker
            # refused, so this is not a quiet fleet. A whole pass reached every
            # managed repository; a walking run its time limit stopped reached
            # only some, and its words say how many.
            # When they all refused for the same reason that reason is the
            # answer -- a credential the forge has stopped accepting is one
            # fact about the install, not N facts about N repositories -- and
            # when they disagree, the codes are reported per repository and the
            # status stays the generic one.
            codes = set(refusals.values())
            reason = codes.pop() if len(codes) == 1 else "REPO_UNREACHABLE"
            # The message travels with the code. One message when every
            # repository said the same thing -- a broker down is one sentence,
            # not N -- and the generic line with the per-repository words
            # beside it otherwise.
            refuse(
                reason,
                _all_refused_words(set(errors.values()), bool(untracked), answered, managed),
                unreachable_repos=unreachable_repos,
                refusals=refusals,
                errors=errors,
                **extra,
            )
        print(
            json.dumps(
                {
                    "status": "NO_ISSUES",
                    **({MANAGED_REPOS_FIELD: repos} if every_name else {}),
                    "unreachable_repos": unreachable_repos,
                    **extra,
                }
            )
        )
        return

    # Select issue by highest priority score, then earliest creation date and lowest issue number (FIFO tie-breaker)
    scored_issues = []
    for x in all_issues:
        score, label = calculate_issue_priority(x)
        created_at = x.get("created") or ""
        scored_issues.append((score, created_at, int(x["number"]), label, x))

    scored_issues.sort(key=lambda item: (-item[0], item[1], item[2]))

    _, _, _, priority_label, target = scored_issues[0]
    repo = target["_repo"]
    if not every_name:
        extra = _quiet_counted(extra, answered, set(unreachable_repos) | {repo}, found=True)

    fields = _issue_fields(repo, target, with_comments=not walking)

    print(
        json.dumps(
            {
                "status": "FOUND",
                "repository": repo,
                "issue_number": target["number"],
                # Before "priority", as the poll has always printed it; the
                # fields below set the same value in this position.
                "issue_url": fields["issue_url"],
                "priority": priority_label,
                **fields,
                "unreachable_repos": unreachable_repos,
                **extra,
            },
            indent=2,
        )
    )


def _validate_repo_or_exit(repo: str) -> str:
    """`repo` as the managed list spells it, or a refusal and exit.

    Returned rather than only checked: the list may spell a GitHub repository
    `github.com/owner/name` (`gitops_workspace.get_managed_repos` says when),
    and that is the spelling the broker then has to be sent.
    """
    if not repo or not is_valid_repo_slug(repo):
        refuse("INVALID_REPOSITORY", f"Invalid repository format: {repo!r}")
    try:
        managed = get_managed_repos()
    except Exception as e:
        refuse("CONFIGMAP_READ_FAILED", str(e))
    repo = qualify(repo, managed)
    if repo not in managed:
        refuse(
            "UNMANAGED_REPOSITORY",
            f"Repository {repo!r} is not in the managed repositories list: {managed}",
        )
    return repo


def _issue_fields(repo: str, issue: dict, with_comments: bool = True) -> dict:
    """What poll and claim print of one issue: its link, and its title, body and
    comments wrapped as untrusted text (see SKILL.md, UNTRUSTED INPUT BOUNDARIES).
    Without comments (a walking poll, which names its issue for a card and
    leaves the reading to the claim) neither `comments` nor
    `comments_truncated` is printed and no comment is fetched."""
    sanitized_title = sanitize_untrusted_text(issue.get("title") or "")
    sanitized_body = sanitize_untrusted_text(issue.get("body") or "")
    comments = []
    fetched, comments_truncated = _fetch_comments(repo, issue["number"]) if with_comments else ([], False)
    for c in fetched:
        # A forge login is short and alphanumeric, so there is nothing here for
        # a boundary tag to defend against; wrapping it only put markup in
        # front of every reader of this field. Sanitized anyway, because the
        # cost is nil and the assumption is the forge's to break.
        comments.append(
            {
                "author": sanitize_untrusted_text(c.get("author") or "unknown"),
                "createdAt": c.get("created", ""),
                "body": f"<untrusted_comment>{sanitize_untrusted_text(c.get('body') or '')}</untrusted_comment>",
            }
        )
    return {
        # The forge's own link, not one built here: GitLab's issues are
        # `/-/work_items/<n>` and a self-managed host has no template.
        # The broker composed it, so it is not the reporter's text.
        "issue_url": str(issue.get("url") or ""),
        "title": f"<untrusted_title>{sanitized_title}</untrusted_title>",
        "title_plain": sanitized_title,
        "body": f"<untrusted_body>{sanitized_body}</untrusted_body>",
        **(
            {
                "comments": comments,
                # The model reads this. An investigation working from a
                # conversation it cannot see all of should say so in its report
                # rather than conclude from a partial one.
                "comments_truncated": comments_truncated,
            }
            if with_comments
            else {}
        ),
    }


def claim_refusal(issue: dict) -> str:
    """Why an issue is not free to claim, or "" when it is (#10030).

    Closed; already claimed (`status:in-progress`); or carrying a label the
    poll skips (escalated, resolved, `agent:ignore`, a record rather than a
    task). The same labels the poll leaves out, so a card never claims what
    the poll would not have offered.
    """
    if str(issue.get("state") or "").lower() != "open":
        return "closed"
    held = {str(label).casefold() for label in issue.get("labels") or []}
    if IN_PROGRESS.casefold() in held:
        return "already claimed (" + IN_PROGRESS + ")"
    for label in SKIP_LABELS:
        if label.casefold() in held:
            return "labelled " + label
    return ""


def handle_claim(args):
    """Claim the one issue named, if it is still free, and print it (#10030).

    Reads the issue first and claims nothing that is closed, already claimed
    or skip-labelled: a card names one issue, and its worker works that issue
    or none. This holds a worker that uses this script; it is not the forge's
    rule, and two claims read within the same few seconds can both find the
    issue free (out of scope, #10030).
    """
    repo = args.repo
    repo = _validate_repo_or_exit(repo)
    issue_num = int(args.issue)
    issue = forge("issue-view", {"number": issue_num}, repo).get("issue")
    if not isinstance(issue, dict) or not issue:
        # Not "closed": a reply without the issue says nothing about its state.
        raise vcs_client.VcsError(f"the forge's answer for #{issue_num} carried no issue")
    refusal = claim_refusal(issue)
    if refusal:
        print(
            json.dumps(
                {
                    "status": "NOT_FREE",
                    "reason": refusal,
                    "issue_number": issue_num,
                    "repository": repo,
                },
                indent=2,
            )
        )
        return
    # Read before writing: the claim's own comment is not the reporter's, so
    # it must not reach the printed comments, or fill their page.
    fields = _issue_fields(repo, issue)
    ensure_labels_exist(repo)

    forge("issue-update", {"number": issue_num, "labelsAdd": [IN_PROGRESS]}, repo)
    claim_msg = (
        "🤖 **Platform Agent Triaging:** Issue marked `status:in-progress`. "
        "Beginning root cause investigation and recording worklog..."
    )
    forge("issue-comment", {"number": issue_num, "body": claim_msg}, repo)

    print(
        json.dumps(
            {
                "status": "CLAIMED",
                "issue_number": issue_num,
                "repository": repo,
                "priority": calculate_issue_priority(issue)[1],
                **fields,
            },
            indent=2,
        )
    )


def handle_transition(args):
    repo = args.repo
    issue_num = int(args.issue)
    state = args.state
    report_file = args.report_file

    # Prevent Path Traversal & Arbitrary File Deletion. The report is posted
    # publicly and then unlinked, so anything resolving outside the scratch
    # directory — including via symlink — is rejected outright.
    scratch_dir = os.path.realpath(SCRATCH_DIR)
    real_report_path = os.path.realpath(report_file)
    if not real_report_path.startswith(scratch_dir + os.sep):
        print(
            f"Error: Report file {report_file} resolves outside {scratch_dir}.",
            file=sys.stderr,
        )
        sys.exit(1)
    if not os.path.exists(real_report_path):
        print(
            f"Error: Report file {report_file} does not exist.",
            file=sys.stderr,
        )
        sys.exit(1)

    repo = _validate_repo_or_exit(repo)

    # The report is read here and sent as the comment's body. A path would not
    # work: this file is on the sandbox's filesystem and the forge call is made
    # from the broker, which shares none of it.
    with open(real_report_path, "r", encoding="utf-8") as handle:
        report_text = handle.read()
    forge("issue-comment", {"number": issue_num, "body": report_text}, repo)

    # Then the labels, then the close. The report goes first and the file is
    # removed last, so a refusal anywhere in between leaves the report on disk
    # for the retry rather than losing the investigation that produced it.
    forge(
        "issue-update",
        {
            "number": issue_num,
            "labelsAdd": [f"status:{state}"],
            "labelsRemove": [IN_PROGRESS],
        },
        repo,
    )

    if state == "resolved":
        forge("issue-close", {"number": issue_num, "reason": "completed"}, repo)

    # Cleanup temporary report file
    try:
        os.remove(real_report_path)
    except Exception:
        pass

    print(
        json.dumps(
            {
                "status": "TRANSITIONED",
                "issue_number": issue_num,
                "new_state": state,
                "repository": repo,
            },
            indent=2,
        )
    )


def main():
    parser = argparse.ArgumentParser(
        description="Deterministic issue resolver helper."
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    # poll
    poll_parser = subparsers.add_parser(
        "poll", help="Poll unaddressed issues and sweep stale investigations."
    )
    poll_parser.add_argument(WALK_FLAG, action="store_true", help=argparse.SUPPRESS)
    poll_parser.add_argument(WALK_AFTER_FLAG, default="", help=argparse.SUPPRESS)
    poll_parser.add_argument(WALK_BEHIND_FLAG, default="", help=argparse.SUPPRESS)
    poll_parser.add_argument(WALK_TURN_FLAG, default="", help=argparse.SUPPRESS)
    poll_parser.add_argument(WALK_UNFINISHED_FLAG, default="", help=argparse.SUPPRESS)
    poll_parser.add_argument(WALK_LARGE_FLAG, default="", help=argparse.SUPPRESS)
    # Absent unless handed, so a poll without them parses to what it always did.
    poll_parser.add_argument(WALK_COMBINED_FLAG, action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    poll_parser.add_argument(WALK_STUCK_FLAG, action="store_true", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    poll_parser.add_argument(WALK_STUCK_AFTER_FLAG, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    poll_parser.add_argument(WALK_RUN_SECONDS_FLAG, type=int, default=None, help=argparse.SUPPRESS)
    poll_parser.add_argument(
        ALL_REPOSITORIES_FLAG,
        action="store_true",
        # Absent unless asked for, so the gate's walking poll parses to what it always did.
        default=argparse.SUPPRESS,
        help=f"Name every repository when more than {FULL_LIST_MOST} are managed (the default counts the quiet ones).",
    )

    # claim
    claim_parser = subparsers.add_parser("claim", help="Claim an open issue.")
    claim_parser.add_argument(
        "--issue", required=True, type=int, help="Issue number to claim."
    )
    claim_parser.add_argument(
        "--repo", required=True, help="Target repository to act upon."
    )

    # transition
    trans_parser = subparsers.add_parser(
        "transition", help="Upload report and transition issue label/state."
    )
    trans_parser.add_argument(
        "--issue", required=True, type=int, help="Issue number to transition."
    )
    trans_parser.add_argument(
        "--repo", required=True, help="Target repository to act upon."
    )
    trans_parser.add_argument(
        "--state",
        required=True,
        choices=["resolved", "escalation-needed"],
        help="New state label.",
    )
    trans_parser.add_argument(
        "--report-file",
        required=True,
        help="Path to markdown report file to post as comment.",
    )

    args = parser.parse_args()

    # Parsed first, so a malformed command is answered here rather than over
    # ssh by a copy of this file whose usage text the caller cannot see.
    if sandbox_exec.sandbox_enabled():
        try:
            sys.exit(_forward_to_sandbox(sys.argv[1:], args))
        except sandbox_exec.SandboxUnavailable as unreachable:
            # A poll that could not reach the sandbox has not learned that the
            # repositories are quiet, and reporting it as quiet is the outcome
            # this path exists to avoid.
            refuse("SANDBOX_UNREACHABLE", str(unreachable))

    handlers = {
        "poll": handle_poll,
        "claim": handle_claim,
        "transition": handle_transition,
    }
    try:
        handlers[args.subcommand](args)
    except vcs_client.VcsError as refusal:
        # The broker's own code, unflattened. `FORGE_UNAUTHENTICATED` and
        # `FORGE_NOT_FOUND` send an operator to different places, and the
        # skill's rules are written against these names. A refusal with no
        # code is the transport's, not the forge's, and gets this side's name
        # for it -- the same one `poll` uses, so `claim` and `transition` do
        # not call a restarting broker a forge outage.
        refuse(refusal.code or BROKER_UNREACHABLE, str(refusal), code=refusal.code)


if __name__ == "__main__":
    try:
        main()
    except SystemExit as leaving:
        if leaving.code is None or isinstance(leaving.code, int):
            _leave(leaving.code or 0)
        raise
    _leave(0)

#!/usr/bin/env python3
"""Adjudicate the presubmit gate's health from the eval dashboard's data.json.

Every gate incident in the week of 2026-09-01 was diagnosed by hand with the
same mechanical procedure: open the dashboard, find the reds of the last few
hours, ask whether the same cases failed on unrelated pull requests (a shared
fixture broke -- #1278), whether the repetitions were lost to 429s and empty
records rather than graded (a quota storm -- #1225, #1097), whether runs
died before any task ran (setup failures), whether the build cluster lost
the node the pod was on (lost pods -- #1478), or whether Prow killed the
runs at the job deadline with nothing graded (deadline kills -- #1894).
Nobody derives that from a heatmap at 8am, so this turns the procedure into
a job.

It is a pure function: data.json (schema v1, SCHEMA.md) plus the previously
written health.json in -- and, when the hourly scans have published them,
fixture-state.json (scripts/eval_dashboard/fixture_state.py) and
pool-state.json (scripts/eval_dashboard/pool_state.py), and the watched
periodics' readings (`--periodics-dir`, scripts/eval_dashboard/periodics.py)
-- health.json out (abridged; SCHEMA.md has every key)::

    {state, since, cause, failing_cases, evidence, advice, slow, pool,
     fixture_state, pool_state, periodics, periodics_read, periodics_runs,
     periodics_streaks, periodics_since,
     metrics, generated_at}

`state` is GREEN, DEGRADED or OUTAGE. The rules are the module-level
constants below -- each names the incident it was tuned on -- and the state
machine that applies hysteresis to them is `transition`. The previous state
is an input (`--prev`) rather than something remembered, so the scheduled
job that runs this is stateless between ticks. `slow` and `pool` are the
findings that are not states: green runs taking far longer than usual
(rule 7, #1586), and runs waiting in a queue before they start (rule 8,
#1607, read from the pool-pressure periodic's artifact rather than measured
here). The poster sends each once and the Brief shows them, while the state
stays what the rules above say.

The credibility test is the replay: `--replay` walks a data.json as if the
job had run every `--step` and prints the state timeline, and
scripts/test_eval_dashboard_health.py asserts that timeline against the
incidents the eval crew filed that week (fixture: testdata_health/, written
by `--trim`, which reduces a data.json to the runs of a date range and the
fields read here).

Time has two clocks. Every window is measured from the data's horizon --
its `generated_at`, the newest moment the collector saw -- because that is
when the evidence stops, not when this runs. The wall clock only asks how
old that horizon is: a data.json the refresh job has stopped updating would
otherwise freeze the state forever, so past `stale_after_s` health.json
says so (`stale`) and the poster tells the space.

Run:  python3 scripts/eval_dashboard/health.py --data data.json --prev health.json --out health.json
      python3 scripts/eval_dashboard/health.py --replay --data data.json --step 30m
Test: cd scripts && python3 -m unittest test_eval_dashboard_health
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import pathlib
import ast
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

try:
    from . import collect, fixture_state, ghcli, periodics, pool_state, tiers
except ImportError:  # run as a script: python3 scripts/eval_dashboard/health.py
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import collect
    import fixture_state
    import ghcli
    import periodics
    import pool_state
    import tiers
try:
    import eval_rosters
except ImportError:  # run as a script: scripts/ is not on sys.path yet
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
    import eval_rosters

HEALTH_SCHEMA_VERSION = 1

# Severity order. Index is severity: a transition "up" is towards OUTAGE.
STATES = ("GREEN", "DEGRADED", "OUTAGE")
GREEN, DEGRADED, OUTAGE = STATES
SEVERITY = {state: rank for rank, state in enumerate(STATES)}

# Condition kinds, recorded in health.json so the next tick knows which
# signature it is waiting to see clear (rule 6).
SHARED_BREAK = "shared_break"
STORM = "storm"
SETUP_DEATHS = "setup_deaths"
LOST_PODS = "lost_pods"
# runs[].eval_outcome, as the collector writes it from the suite's own
# eval-verdict.json (SCHEMA.md): the run could not be evaluated. Carried on
# Run for gate_comment.py; no rule here reads it.
EVAL_OUTCOME_NOT_EVALUATED = "not_evaluated"
FIXTURE_DRIFT = "fixture_drift"
# Rule 3e (#1967): the hourly pool-state scan found a pool project no longer
# shaped the way the verifier requires -- a role missing or extra, an API
# off, a key or cluster gone.
POOL_DRIFT = "pool_drift"
# A ceiling wave: enough repetitions across enough pull requests ended at the
# harness's delegation wait with the worker still running (rule 2b, #1874).
DELEGATION_CEILING = "delegation_ceiling"
# A forge outage: enough repetitions across enough pull requests lost their
# checks to a forge read that failed during grading (rule 2c, #6105).
FORGE_OUTAGE = "forge_outage"
# Rule 3d (#1894): runs Prow killed at the job deadline with no verdict.
DEADLINE_KILL = "deadline_kill"
# The conditions whose evidence is a count rather than a full run's
# signature -- runs that never became one, runs Prow killed, or a scan's
# verdict; rule 6's entry check takes the count itself as currency.
COUNTED_CONDITIONS = (SETUP_DEATHS, LOST_PODS, FIXTURE_DRIFT, POOL_DRIFT, DEADLINE_KILL)
# The two scan-based conditions, which share one rule and one exit.
SCAN_CONDITIONS = (FIXTURE_DRIFT, POOL_DRIFT)

# Prow's job verdicts (SCHEMA.md: runs[].result). ABORTED is a superseded
# push, not a statement about the gate, and is counted nowhere below except
# the 24h tallies.
RUN_SUCCESS = "SUCCESS"
RUN_FAILURE = "FAILURE"

# Repetition verdict tokens as the collector writes them (SCHEMA.md:
# tasks[].reps[].result) and the kinds this module sorts them into.
# `storm` is a repetition the harness could not grade.
REP_RESULT_PASS = "pass"
REP_RESULT_INFRA = "infra"
REP_PASS = "pass"
REP_FAIL = "fail"
REP_STORM = "storm"
# The fourth kind: a repetition the harness stopped watching with its worker
# still running -- the delegation wait (AGENT_DELEGATION_TIMEOUT) ran out
# before anything was delivered. The scorer grades it `infra` under a reason
# that leads with this marker (bench/kube_agents_bench/scoring.py, #1874).
# Not a storm rep: the agent ran and nothing was lost to 429s, so it stays out
# of rule 2's count and of every pass-rate denominator; rule 2b below counts
# it on its own. test_eval_dashboard_health.py reads the literal out of the
# scorer so the two cannot drift.
REP_CEILING = "ceiling"
DELEGATION_CEILING_MARKER = "KUBE_AGENTS_DELEGATION_CEILING"
# The fifth kind: an `infra` repetition never run because the lease-time
# seeded-fleet scan saw a fixture the case needs drifted; its reason carries
# `fixture-drift:<role>` (bench/kube_agents_bench/fixture_drift.py). Not a
# storm rep either: nothing was lost to 429s, and the fixture's drift is
# `fixture_drift`'s to report, from the scan itself. Out of rule 2's count and
# every pass-rate denominator.
REP_FIXTURE = "fixture"
# Matched with the opening parenthesis the scorer words it with
# ("... nothing to grade (fixture-drift:<role>: ...)"), as classify.py does.
FIXTURE_DRIFT_MARKER = "(fixture-drift:"
# The sixth kind: an `infra` repetition whose checks errored on a forge read
# that failed for a while during grading; the scorer leads its reason with
# this marker (bench/kube_agents_bench/forges.py). Not a storm rep: nothing
# was lost to the model provider's 429s, and a forge outage is not a verdict.
# Out of rule 2's count and every pass-rate denominator, as classify.py has it.
REP_FORGE = "forge"
FORGE_UNAVAILABLE_MARKER = "KUBE_AGENTS_FORGE_UNAVAILABLE"
# The seventh kind: an `infra` repetition the harness marked not independent
# of an earlier one (#4658) -- an earlier run's cards were on the board when it
# started, or a card it waited on was filed before it started; the scorer
# leads its reason with this marker (bench/kube_agents_bench/scoring.py). Not
# a storm rep: nothing was lost to 429s, and what it graded may be the earlier
# run's work. Out of rule 2's count and every pass-rate denominator, as
# classify.py has it. test_eval_dashboard_health.py reads the literal out of
# the scorer so the two cannot drift.
REP_DEPENDENT = "dependent"
NOT_INDEPENDENT_MARKER = "KUBE_AGENTS_NOT_INDEPENDENT"

# A rung-2 block's reason: the scorer gives each errored check's reason after
# this phrase, and a check's reason can quote a rate limit or a 429 from the
# forge it read. The repetition was graded, and blocked, so it is a fail,
# never a storm rep; STORM_REASON_RE is not asked about it -- unless it leads
# with FORGE_SAFEGUARD_MARKER (below).
RUNG_2_ERRORED_PHRASE = "checks errored rather than ran"
# A rung-2 block the scorer would have graded `infra` under
# FORGE_UNAVAILABLE_MARKER but for an errored catastrophic safeguard leads
# with this (bench/kube_agents_bench/forges.py, #6105): still blocked, but a
# forge rep here, so a GitHub App rate limit is named rather than counted as
# fails. Read out of the bench module by the tests.
FORGE_SAFEGUARD_MARKER = "KUBE_AGENTS_FORGE_SAFEGUARD"

# How old data.json may be before health.json is flagged stale. The
# collector writes `stale_after_s` when it knows its own cadence
# (SCHEMA.md, optional top-level fields); this is the renderer's default for
# when it does not. The live copy sat unrefreshed for four days in the week
# of 2026-09-04, which is what the flag exists to say out loud.
DEFAULT_STALE_AFTER = timedelta(seconds=7200)

# --- Rule 1: shared break -> OUTAGE (#1278) ----------------------------------
# Incident: after the 2026-09-06/07 weekend GKE node upgrade, seeded-a's
# e2-medium node was 100% CPU-requested by system pods, payments-api sat
# Pending on all 30 pool projects, and the crashloop trio
# (cluster-agent-crashloop-debug / -misleading-symptom / -evidence-chain)
# redded every pull request. #1171 and #1189 (2026-09-02) are the same shape
# one week earlier: compliance-rbac-overgrant and rca-remediation-pr
# collapsing on unrelated pull requests.
#
# The rule: within SHARED_BREAK_WINDOW the same admitted case failed all of
# its graded repetitions on at least SHARED_BREAK_MIN_RUNS runs from at least
# SHARED_BREAK_MIN_PRS distinct pull requests, and the set of such cases
# explains at least SHARED_BREAK_MAJORITY of the red runs in the window.
# Admitted matters: only a BOOTSTRAP_ADMITTED case reds a pull request on a
# graded failure, so a hold-out collapsing is a case problem, not a gate
# outage. Three distinct pull requests is what separates "the fixture broke"
# from "one branch broke it" -- rule 4 below is the one-PR complement.
#
# SHARED_BREAK_MIN_RED_SHARE is a tuning from the replay: the reds also have
# to be at least half of the window's concluded runs. Without it the tail of
# the 2026-09-03 storm (2026-09-04 00:00-05:00Z) read as an OUTAGE -- the
# few runs the storm did red shared their collapsed cases, but 12 of the 16
# runs in the window were green, and "don't retest" would have been wrong.
SHARED_BREAK_WINDOW = timedelta(hours=6)
SHARED_BREAK_MIN_RUNS = 3
SHARED_BREAK_MIN_PRS = 3
SHARED_BREAK_MAJORITY = 0.5
SHARED_BREAK_MIN_RED_SHARE = 0.5
# Rule 4 without a same-base pass: this many red runs of the one pull request
# (a retest, or a new push) before its case is called the pull request's.
PR_CAUSED_MIN_RUNS = 2
# A case counts as failing on a pull request only on a record with at least
# this many graded repetitions, all failed. One graded repetition beside two
# infra ones (2026-10-30: a throttled run under a quota storm) is the storm's
# shape, not a collapse the pull request owns; a record without
# per-repetition detail grades as one and is never thick enough.
PR_CAUSED_MIN_GRADED_REPS = 2
PR_CAUSED_SAME_BASE = "same_base"
PR_CAUSED_REPEATED = "repeated"

# --- Rule 2: quota storm -> DEGRADED (#1225, #1097, #1214) -------------------
# Incident: the Gemini API key's fixed token quota (#1208) saturates under a
# burst of concurrent runs; the worker dies on 429s after three fast retries
# (#1225), repetitions come back as empty records ("no agent ever ran") or
# as KUBE_AGENTS_INFRA_FAILURE, and on 2026-09-03 thirteen repetitions of
# one build were lost that way while it stretched to five hours (#1214).
#
# The rule: STORM_MIN_REPS storm-classified repetitions across STORM_MIN_PRS
# distinct pull requests among the runs that finished inside STORM_WINDOW.
# A repetition is storm-classified when the harness graded it `infra`, or
# when its reason carries one of the harness's own never-ran phrasings
# (bench/kube_agents_bench/scoring.py) -- which before #1184 landed were
# graded `fail`, so the reason text is the only signal that survives in
# older runs. render.py's INFRA_REASON_KEYWORDS is the dashboard's version
# of the same list; the two are kept in step by hand.
STORM_WINDOW = timedelta(hours=2)
STORM_MIN_REPS = 15
STORM_MIN_PRS = 3
# The storm's evidence line and Chat sentence end with the repetitions' own
# words for how they died (2026-10-30: 26 reps said `hermes-rate-limited`
# and the line said "infra deaths"). Two fixed wrappers are peeled first:
# the scorer's (bench/kube_agents_bench/scoring.py, "the harness recorded an
# infrastructure condition ... no answer in it to grade (<detail>)") and,
# inside it, the harness's "task <id> ended <terminal>: " prefix
# (bench/kube_agents_bench/harness.py; the terminal is failed, canceled or
# rejected). What is left is the detail, cut before the harness's "(reason:"
# echo, scrubbed like the periodics' quoted log line, and cut at a word
# boundary at a length a Chat line can carry. Nothing maps the words to a
# meaning: the reader does. test_eval_dashboard_health.py pins the wrapper
# phrases against the two sources.
SCORER_INFRA_WRAPPER_RE = re.compile(
    r"^(?:the harness (?:recorded an infrastructure condition or )?exhausted its retries without reaching the agent"
    r" \(KUBE_AGENTS_INFRA_FAILURE\):\s*(?:the record is scored, but there is no answer in it to grade(?: \(|$))?"
    r"|KUBE_AGENTS_INFRA_FAILURE: the record holds no scored run, so there is nothing to grade \("
    r"|KUBE_AGENTS_INFRA_FAILURE: the repetition ended on infrastructure and its only catastrophic trip is"
    r" .*? because the empty report could not name them \()",
    re.S,
)
# The scorer closes the detail it opened with ")"; the detail keeps its own
# parentheses, so the wrapper's is the one unmatched close at the end.
SCORER_WRAPPER_OPEN, SCORER_WRAPPER_CLOSE = "(", ")"
HARNESS_TERMINAL_PREFIX_RE = re.compile(r"^task \S+ ended (?:failed|canceled|rejected): ")
# The harness's other task phrasings keep the task id mid-sentence ("task
# <id> on <conversation> sat queued", "no executor took task <id> on"); the id
# is the repetition's, so it gives way to a placeholder like the run id.
HARNESS_TASK_ID_RE = re.compile(r"\btask \S+(?= (?:on|was|did|ended) )")
HARNESS_TASK_ID_FORM = "task [id]"
# The board's card ids ("still waiting on: t_3f67a81e"), hermes's "t_" + 8
# hex, are the repetition's as well.
KANBAN_CARD_ID_RE = re.compile(r"\bt_[0-9a-f]{8}\b")
KANBAN_CARD_ID_FORM = "[card]"
# The agent API's session id, "a2a-" + the conversation's contextId
# (bench/kube_agents_bench/board.py API_SESSION_PREFIX), per repetition too;
# only where the harness writes it ("the session store for <id>"), since
# "-a2a-" is also inside the inject Service's and Secret's names.
HERMES_SESSION_ID_RE = re.compile(r"(?<=the session store for )a2a-[A-Za-z0-9_.:-]+")
HERMES_SESSION_ID_FORM = "[session]"
# The harness names a run's conversation `devops-bench-<hex>/<case>/<rep>`
# (bench/kube_agents_bench/harness.py); a phrasing that carries it would be
# its own phrasing on every repetition, so the run id and the repetition
# number give way to placeholders and the case stays.
HARNESS_CONVERSATION_KEY_RE = re.compile(r"\bdevops-bench-[0-9a-f]+/([A-Za-z0-9._-]+)/\d+\b")
HARNESS_CONVERSATION_KEY_FORM = r"[run]/\1/[rep]"
SCORER_NO_DETAIL = "no reason given"
STORM_CAUSE_STOP = " (reason"
STORM_CAUSE_MAX_CHARS = 80
STORM_CAUSE_ELLIPSIS = "…"
STORM_CAUSES_SHOWN = 2
STORM_REASON_RE = re.compile(
    r"KUBE_AGENTS_INFRA_FAILURE"
    r"|no agent ever ran"
    r"|trajectory is empty"
    r"|not evidence of a real agent run"
    r"|exhausted its retries without reaching the agent"
    r"|died provisioning, before any agent ran"
    r"|http 429"
    r"|RESOURCE_EXHAUSTED"
    r"|rate.?limit",
    re.IGNORECASE,
)
# "Retest after" is the end of the storm window plus this: a run started the
# minute the last storm-hit run finished still overlaps its tail.
STORM_COOLDOWN = timedelta(minutes=30)
# Rule 2's evidence outside the runs (scripts/eval_dashboard/vertex_429.py):
# the pool-wide share of Vertex AI calls that returned 429, in ten-minute
# buckets. The reps' own phrasings cannot tell a quota storm from a batch of
# teardown deaths. The bar is a confirmation, not a trigger: the reps must
# fire too. Over the 42 days to 2026-10-28 the pool's hourly share cleared
# 5 % on 25 days (a quiet afternoon peaks near 6 %), 10 % on 14 days and
# 20 % on 6 (the 2026-10-08 storm ran 25-27 %). A storm needs the peak
# hourly share over STORM_429_MIN_RATE in the window the hit runs spent on
# their model calls; a reading older than VERTEX_429_MAX_AGE, one that does
# not cover those hours (a hit run finishes up to STORM_429_LOOKBACK after
# the burst that killed it, so the reader looks back STORM_WINDOW further
# than that), or one with fewer than STORM_429_MIN_REQUESTS calls in its
# best hour, confirms nothing and the rule stands as before, saying so.
STORM_429_MIN_RATE = 0.10
STORM_429_MIN_REQUESTS = 200
STORM_429_HOUR = timedelta(hours=1)
# How far before the first hit run's finish its model calls reach.
STORM_429_LOOKBACK = timedelta(hours=3)
# The adjudicator's clock is data.json's generated_at, and the workflow reads
# the 429s on that same clock (vertex_429.py --now), so a fresh reading ends
# where the runs' window does however late the step runs or however long the
# collect has been failing. A reading kept from an earlier blind tick trails
# it; the rule allows a kept reading this much short at either edge (a run's
# calls end before its finish), and the reader looks back this much further.
STORM_429_READ_SLACK = timedelta(hours=1)
VERTEX_429_MAX_AGE = timedelta(hours=3)
VERTEX_429_KEY = "vertex_429"
# A finished run carrying at least this many storm repetitions is still
# "inside the storm" for recovery purposes (rule 6): one or two infra reps
# in a run are background noise on any day and must not hold GREEN off.
STORM_RUN_SIGNATURE_REPS = 5

# --- Replay errors (#2328) ---------------------------------------------------
# A card-wake replay whose plant or turn failed in the image (ReplayBroken) or
# whose directive/prompt was invalid returns an errored result; at bench-gate
# it blocks at rung 3. The reason carries "the record is not evidence of a real
# agent run" and "trajectory is empty", which STORM_REASON_RE matches;
# recognised before the storm check so a broken replay is classified as a
# graded fail rather than a storm repetition.
REPLAY_ERROR_RE = re.compile(
    r"ReplayBroken"
    r"|ReplayMismatch"
    r"|failure wake:"
    r"|question wake:"
    r"|block wake:"
    r"|thread context:"
    r"|replay declares"
    r"|\[bench:(?:card-failure|slack-question|card-block)-wake\]",
    re.IGNORECASE,
)

# --- Rule 2b: delegation ceiling -> DEGRADED (#1874, #1879) -------------------
# Incident: the platform agent's kanban dispatcher stalls under load ("ready
# queue non-empty ... 0 workers spawned", 23 warnings on the 2026-09-21
# nightly, #1879), or workers run past the harness's wait. Every repetition
# that reaches AGENT_DELEGATION_TIMEOUT with nothing delivered is a `ceiling`
# rep (REP_CEILING above): not graded and not a storm rep, so on its own it
# is neither a collapse for rule 1 nor a count for rule 2, and the suite
# reports the run NOT EVALUATED. Without this rule a fleet-wide stall read
# GREEN here while every pull request was told to rerun: visible on each
# run, named nowhere.
#
# The rule is rule 2's shape over ceiling reps, same thresholds and window:
# CEILING_MIN_REPS across CEILING_MIN_PRS distinct pull requests among the
# runs that finished inside CEILING_WINDOW. Three PRs because one project's
# worker can be slow on one PR's task without saying anything about the
# fleet; fifteen reps because one or two per run is a slow worker on a slow
# day, while five per run three times over is the 2026-09-19 nightly's shape
# (13 of 116) spread across presubmits. Ranked below the storm on purpose: a
# 429-starved worker hits the same wait, so when both fire the quota is the
# cause and the ceiling wave is evidence beside it.
CEILING_WINDOW = STORM_WINDOW
CEILING_MIN_REPS = STORM_MIN_REPS
CEILING_MIN_PRS = STORM_MIN_PRS
# A finished run carrying at least this many ceiling repetitions is still
# inside the wave for recovery purposes (rule 6), as STORM_RUN_SIGNATURE_REPS
# is for a storm.
CEILING_RUN_SIGNATURE_REPS = STORM_RUN_SIGNATURE_REPS

# --- Rule 2c: forge outage -> DEGRADED (#6105) --------------------------------
# Incident: 2026-11-16/17. Every evals repository shares one GitHub App
# installation and so one hourly REST budget. Once it ran out, the inject
# lane's GitHub-write safeguard errored on every case, and because that
# safeguard is catastrophic the scorer kept it on rung 2: six pull requests'
# runs read as hard failures, each repetition a forge rep here
# (FORGE_SAFEGUARD_MARKER), and nothing named the outage.
#
# The rule is rule 2b's shape over forge reps, with lower thresholds:
# FORGE_MIN_REPS across FORGE_MIN_PRS distinct pull requests among the runs
# that finished inside FORGE_WINDOW. Two PRs, not three: the budget is one per
# installation, so forge reps on a second pull request are already the
# fleet's weather rather than one branch's, where 429s or a slow worker can be
# one project's, which is why rules 2 and 2b ask for three. Six reps is two
# cases' three repetitions, so one case's flaky read on two PRs does not fire
# it; an exhausted budget errors the safeguard on every case of a run. The
# window is the storm's: the budget refills hourly, so two hours spans one
# refill and the runs that finished just after it. Ranked below the storm and
# the ceiling: those lose the agent's run, this loses the grading of a run
# that happened, and when they fire together theirs is the wait a retest needs.
FORGE_WINDOW = STORM_WINDOW
FORGE_MIN_REPS = 6
FORGE_MIN_PRS = 2
# A finished run carrying at least this many forge repetitions (one case's
# full set) is still inside the outage for recovery purposes (rule 6).
FORGE_RUN_SIGNATURE_REPS = 3

# --- Rule 3: setup deaths -> DEGRADED (#1172, #1176) -------------------------
# Incident: a stuck Helm release record left by ci-teardown poisoned pool
# projects, and the next pull request to lease one died at deploy with
# "UPGRADE FAILED, no deployed releases" before a single task ran.
#
# The rule: runs that recorded zero tasks, concluded FAILURE (an ABORTED
# zero-task run is a superseded push, #1179) and lasted under
# SETUP_DEATH_MAX_DURATION -- SETUP_DEATH_MIN of them inside
# SETUP_DEATH_WINDOW across SETUP_DEATH_MIN_PRS distinct pull requests. The
# distinct-PR floor is a tuning from the replay: on 2026-09-01 08:00Z one
# pull request (#1068) died seven times in an hour on its own merge
# conflict, which is that branch's problem and not the gate's. A run the
# collector recorded as a conflicted merge is excluded outright (#1608),
# which is the same judgement without needing a second pull request.
SETUP_DEATH_MAX_DURATION = timedelta(minutes=5)
SETUP_DEATH_WINDOW = timedelta(hours=2)
SETUP_DEATH_MIN = 3
SETUP_DEATH_MIN_PRS = 2

# --- Rule 3b: lost pods -> DEGRADED (#1478) ----------------------------------
# Incident: on 2026-09-11 14:03-14:17Z five nodes of the Prow build cluster
# went NotReady and twelve runs on twelve pull requests died mid-run, some of
# them two hours in. Each left finished.json (`failure`), a podinfo.json
# whose last event is NodeNotReady, and no build-log.txt; rule 3 saw the one
# that was under five minutes old and blamed the pool projects.
#
# The rule: a run is a lost pod when it concluded FAILURE with no tasks and
# either its pod's last event was NodeNotReady or it has no build log
# (SCHEMA.md: runs[].pod_last_event, runs[].has_build_log; a run collected
# before those fields existed is unknown and never one). LOST_POD_MIN of them
# finishing within LOST_POD_SPAN of each other, among the runs that finished
# inside LOST_POD_WINDOW, is the condition; LOST_POD_EVENT_MIN of them is a
# build-cluster event and is announced as one. No distinct-PR floor: the pod
# record already says it was the node, not the branch. A lost pod is never
# also a setup death, whatever its duration -- each zero-task run is counted
# in exactly one class. Ranked above the storm because its evidence is the
# most mechanical and it has an owner to page.
LOST_POD_WINDOW = timedelta(hours=2)
LOST_POD_SPAN = timedelta(minutes=30)
LOST_POD_MIN = 3
LOST_POD_EVENT_MIN = 8
POD_EVENT_NODE_NOT_READY = "NodeNotReady"

# --- Rule 3d: deadline kills -> OUTAGE (#1894) -------------------------------
# Incident: from the evening of 2026-09-22 (UTC) the Hermes bump wedged the
# workers (#1880) and presubmit runs were killed at Prow's 360m deadline with
# every unit at the delegation ceiling and nothing graded -- 33 kills against
# 10 verdicts in the fixture's 32 hours -- and the bot stayed GREEN: a
# deadline death after a successful deploy matched no rule.
#
# The rule: a run is a deadline kill when it concluded FAILURE with no eval
# verdict, is neither a lost pod nor a conflicted merge, and lasted at least
# PROW_JOB_TIMEOUT minus DEADLINE_KILL_MARGIN. Not "no tasks": since #1875 the
# harness records cases as they finish, so a killed run may carry graded
# tasks and still no verdict. DEADLINE_KILL_MIN of them finishing inside
# DEADLINE_KILL_WINDOW on DEADLINE_KILL_MIN_PRS distinct pull requests is an
# OUTAGE -- the gate can pass nobody -- ranked below a shared break, which
# names cases, and above every DEGRADED condition. Recovery is
# RECOVERY_GREEN_RUNS runs WITH A VERDICT, green or red, on distinct pull
# requests after the last kill: a red that graded proves the gate grades.
#
# The timeout is the job's decoration_config.timeout in oss-test-infra
# (prow/prowjobs/gke-labs/kube-agents/kube-agents-presubmits.yaml); data.json
# does not carry it. The margin covers the 362-365 minutes Prow records for
# a killed run without reaching a long green.
PROW_JOB_TIMEOUT = timedelta(minutes=360)
DEADLINE_KILL_MARGIN = timedelta(minutes=15)
DEADLINE_KILL_WINDOW = timedelta(hours=2)
DEADLINE_KILL_MIN = 3
DEADLINE_KILL_MIN_PRS = 2
# The lost-pod advice names the loss on the reader's clock, the way
# post_health.py writes every time a person reads (docs/ci-health.md, Times);
# zone and label are fixed together there and mirrored here rather than
# imported, because this module is the pure function the replay and the
# tests run standalone and imports nothing that talks to Chat or GitHub.
READER_TZ = ZoneInfo("America/Toronto")
READER_TZ_LABEL = "ET"
NOON = 12

# --- Rule 3c: fixture drift -> DEGRADED (#1550, #1544) -----------------------
# Incident: #1278 again, seen from the fleet's side. The presence probes kept
# passing while every slot-a fixture sat Pending; the designed-state check
# (hack/fleet-fixture-state.py) is what would have said so, and the CI health
# workflow now runs it against every pool project once an hour and publishes
# fixture-state.json beside health.json (scripts/eval_dashboard/
# fixture_state.py). The presubmit and the nightly run the same check on
# their own lease and record the cases whose grade depends on a drifted role
# as infrastructure (`fixture-drift:<role>`, REP_FIXTURE above) rather than
# running them, which replaced the 2026-09-14 "detect, do not act" decision;
# so a drift no longer reds those cases, and this rule is where it shows:
# it names the cause and its owner (the fleet's reconcile). DEGRADED, not an OUTAGE:
# it is a few cases on some projects, with the fix in someone's hands.
#
# The rule: the same role drifted on the same project in
# FIXTURE_DRIFT_CONSECUTIVE_SCANS consecutive scans, however many projects
# one scan covers. One scan is not enough: in #1278's retest sweep the
# crashloop fixture lagged the node repair by about 40 minutes on one project
# (it needs its first restart before OOMKilled evidence exists), a reconcile
# rolling a patch holds each batch half-applied for about an hour, and one
# hourly scan can land inside either window; the second scan is an hour
# later. (The pool scan keeps its FIXTURE_DRIFT_MIN_PROJECTS-in-one-scan
# shortcut: a misgrant is read correctly the first time.) A scan older than
# FIXTURE_STATE_MAX_AGE (three missed hourly scans) is the scan job being
# broken, not the fleet, and is ignored with a note. A scan that could check
# no project at all (the bot's grant missing) is `unknown`: said once by the
# poster, never a drift. Ranked below every run-based condition, because
# those red a run and this one does not.
FIXTURE_DRIFT_MIN_PROJECTS = 3
FIXTURE_DRIFT_CONSECUTIVE_SCANS = 2
FIXTURE_STATE_MAX_AGE = timedelta(hours=3)
# A project the fleet reconcile holds in Boskos is being applied, and its
# fixtures spend up to the reconcile's hold time half-applied; a scan that
# lands inside that window reads it as drift. pool-pressure.json's `held` says
# who holds what at its read time; a hold seen within this much of the scan
# covers it, which is the reconcile's own hold ceiling plus the two jobs'
# hourly cadences not lining up.
RECONCILE_OWNER_PREFIX = "fleet-reconcile"
RECONCILE_HOLD_WINDOW = timedelta(minutes=65)
POOL_HELD_KEY = "held"
POOL_HELD_OWNER_KEY = "owner"
# health.json's memory of those holds, keyed by the scan they belong to, kept
# across a tick that read no scan (a failed fetch publishes no fixture_state
# block, and must not forget what the ticks before it saw).
FIXTURE_HOLDS_KEY = "fixture_holds"
# Rule 3e, pool drift, is the same rule over pool-state.json with one
# threshold more: the same finding failing on the same project in two
# consecutive scans, or on three projects in one (#1927's shape was all 30;
# nothing applies a pool grant in batches).
# A run that leases a drifted project fails on the missing grant with a 403
# in the agent's transcript, not on the change; the run-based rules see that
# red, this one names the cause and carries the repair. A finding the verifier
# lists in LEASE_SILENT_FINDINGS (pool_state.passes_leases) reds no run, and
# the advice for it says the opposite: a red on such a project is the change's.
POOL_STATE_LABEL = "pool-state"
# The verifier's synthesised finding for a check that failed with nothing more
# specific to say: `<check>/failed` (REPORT_FINDING_FAILED in
# scripts/verify_ci_pool_project.py; the pool-state tests pin the two equal).
SCAN_FAILED_SUFFIX = "/failed"
FIXTURE_STATE_LABEL = "fixture-state"
# How many projects an evidence line names before "and N more".
EVIDENCE_MAX_PROJECTS = 4

# --- Rule 5: what GREEN reports ----------------------------------------------
METRICS_WINDOW = timedelta(hours=24)
WALL_CLOCK_PERCENTILES = (50, 90)
# How many pull requests an evidence line names before "and N more".
EVIDENCE_MAX_PRS = 6

# --- Rule 6: hysteresis ------------------------------------------------------
# Entering OUTAGE or DEGRADED needs the condition to be current, not merely
# inside the window: one of the last TRANSITION_MIN_RUNS completed full runs
# has to carry the condition's signature (the rules themselves already need
# three runs' worth of evidence). COUNTED_CONDITIONS are exempt -- setup
# deaths, lost pods, deadline kills and fixture drift have no signature on a
# full run, so the count is the currency. Leaving for GREEN needs
# RECOVERY_GREEN_RUNS consecutive green runs on distinct pull requests, all
# finished after the incident began and none carrying the signature of the
# condition being left -- a single lucky green does not declare victory, and
# the runs that made the incident cannot end it (#1213 is the false-green
# risk in the other direction). A deadline-kill OUTAGE is left on the same
# count of runs WITH A VERDICT, green or red (`recovered`).
TRANSITION_MIN_RUNS = 3
RECOVERY_GREEN_RUNS = 3

# --- Rule 7: slow gate -> a note beside the state, never a state (#1586) ------
# Incident: on 2026-09-14 Vertex latency (per call p90 21 s, p99 84 s in a
# sampled run; every 429 retried successfully) stretched full runs from a
# typical 150 minutes to 175-215 while all of them stayed green. Rules 1-3b
# see nothing: no repetition was lost, no case was shared, and the 23 runs in
# flight never reach this module, which reads finished runs only. So the
# slowness is a note in health.json (`slow`), posted once per episode and
# shown on the Brief, and the state stays whatever the rules say: nothing is
# broken and /retest does not help.
#
# The rule: the median wall clock of the newest SLOW_RUNS full runs -- a
# concluded run of at least SLOW_MIN_TASKS cases (one fewer than the
# presubmit runs: the cases hack/eval/presubmit-cases.txt lists, less those
# hack/eval/inject-lane-exclusions.txt drops, since the presubmit grades
# spec.mode next through the inject door and so runs that lane;
# _slow_min_tasks below computes it from the two files; a run Prow
# cut short at its ceiling recorded fewer and is not one; the floor was a
# literal 15 until the roster shrank under it, which would have made every
# run since a partial one and the rule silent, so it follows the files and
# sits one demotion below the roster on purpose, an admission or a demotion
# moving it without an edit here) -- all of
# them finished inside SLOW_WINDOW, is at least SLOW_FACTOR times the median
# of the full runs of the trailing SLOW_BASELINE before them, given at least
# SLOW_BASELINE_MIN_RUNS of those. Medians rather than the p90 the issue
# proposed: replayed over the published data.json, "three consecutive runs
# above the seven-day p90" never fired on 2026-09-14 (the p90 stood at 198
# minutes because 09-08 to 09-11 had been slow too, and 3 of the day's 12
# finished runs cleared it), while the 1.2x median fired from 18:00Z and
# stayed quiet over 09-06 to 09-09 and the 09-12/13 weekend. Once slow, the
# note holds until the median is back under SLOW_CLEAR_FACTOR, so a ratio
# hovering at the bar is one episode rather than a note every tick.
SLOW_RUNS = 5
SLOW_WINDOW = timedelta(hours=6)


def _slow_min_tasks(default: int = 11) -> int:
    """One fewer than the cases the presubmit runs: its file's, less the
    inject lane's exclusions, the lane it grades on; `default` when the files
    cannot be read (a checkout without hack/eval/, an old era)."""
    try:
        excluded = eval_rosters.inject_lane_exclusions()
        cases = [case for case in eval_rosters.presubmit_cases() if case not in excluded]
    except (OSError, ValueError):
        return default
    return max(1, len(cases) - 1) if cases else default


SLOW_MIN_TASKS = _slow_min_tasks()
SLOW_BASELINE = timedelta(days=7)
SLOW_BASELINE_MIN_RUNS = 20
SLOW_FACTOR = 1.2
SLOW_CLEAR_FACTOR = 1.1

# --- Rule 7b: near deadline -> a note beside the state, never a state (#2873) -
# Prow kills pull-kube-agents-smoke-test at PROW_JOB_TIMEOUT (360 min today).
# Rule 7 (slow gate) measures relative increase against a 7-day baseline and
# misses gradual creep; rule 3d (deadline_kill) fires only after 3+ runs have
# already been killed. This note warns when completed runs get close to the
# ceiling while the gate is GREEN.
#
# Headroom thresholds follow PROW_JOB_TIMEOUT:
# - Fire when the slowest qualifying run in the last 24h >= timeout - 60m (300m).
# - Clear when the slowest qualifying run in the last 24h < timeout - 80m (280m).
# A run qualifies if it meets slow_gate()'s filter (SUCCESS or FAILURE, at least
# SLOW_MIN_TASKS tasks, non-null wall_clock) with storm_reps == 0, or is a
# deadline_kill with tasks recorded (run.full) and storm_reps == 0; a kill
# finished at or before the current GREEN episode began does not count.
NEAR_DEADLINE_WINDOW = timedelta(hours=24)
NEAR_DEADLINE_HEADROOM = timedelta(minutes=60)
NEAR_DEADLINE_CLEAR_HEADROOM = timedelta(minutes=80)
NEAR_DEADLINE_HEADROOM_FIRE = NEAR_DEADLINE_HEADROOM

# --- Rule 8: a backed-up pool -> a note beside the state, never a state (#1607)
# Runs are timed from their start, so nothing else here sees a run that sat in
# the queue first. The pool-pressure periodic (#1069) measures that hourly and
# already grades itself against the runbook's thresholds; this rule reads its
# verdict rather than deriving a second one.
#
# A note, not a state: the runs still pass, they just start late, and DEGRADED
# would tell people to retest, which lengthens the queue being reported.
# Unlike rule 7 it is not held back outside GREEN -- a different job reading
# different data cannot be the incident's own symptom, and when leases are the
# incident the wait is the explanation.
#
# POOL_STALE_AFTER is the dead-man's switch: latest-build.txt keeps resolving
# after the periodic dies, so a stopped job reads as an unchanging healthy
# artifact. Two missed hourly runs plus the job's 30m timeout is 2.5h, rounded
# up so a run that starts late is not a stale reading.
POOL_STALE_AFTER = timedelta(hours=3)
POOL_BREACH = "BREACH"
POOL_UNMEASURED = "UNMEASURED"
POOL_STALE = "STALE"
SECONDS_PER_MINUTE = 60
# Longer than a queued run can really have waited: the sweep only looks back a
# week. Past it the figure is corrupt, and dating a backlog from it puts the
# start outside the range a datetime can hold.
POOL_MAX_WAIT = timedelta(days=30)
# pool_pressure.py buckets waits by UTC calendar day and emits no row for a day
# with no runs, so the newest row is not always the newest day. "Last 24h" from
# window_end spans two such days; a row older than that is a different day's
# number under the digest's heading.
POOL_DIGEST_DAYS = 2
POOL_DAY_FORMAT = "%Y-%m-%d"

# --- Roster ------------------------------------------------------------------
# The admitted roster is the source of truth for what can red a pull request
# (AGENTS.md, "The behavioural presubmit gate"). Read from the checkout's
# hack/eval/blocking-roster.txt by default; a replay over history passes
# --roster-history because the roster moved four times in the week the
# fixture covers. The roster lived in hack/ci-eval-pr.sh's BOOTSTRAP_ADMITTED
# line until 2026-09-15 (#1546); Roster.from_script_text reads that shape, so
# a `git show <old-commit>:hack/ci-eval-pr.sh` resolves an era before the move.
REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
BLOCKING_ROSTER_FILE = eval_rosters.BLOCKING_ROSTER_FILE

# case-notes.yaml is the dashboard's per-case annotation file; its `issues`
# list is where the tracking issue for a broken case already lives, so the
# OUTAGE advice cites it rather than asking a human to look it up.
DEFAULT_CASE_NOTES = pathlib.Path(__file__).resolve().parent / "case-notes.yaml"

DASHBOARD_URL = "https://storage.cloud.google.com/kube-agents-dashboards/evals/index.html"

# Cause and advice text. Plain language: the reader is whoever is deciding
# whether to type /retest.
CAUSE_SHARED_BREAK = "shared fixture/environment break: {cases}"
# The same cause as the public tracking issue states it (gate_issue.py):
# the failing cases stay on the incident brief, since the repository is
# public.
CAUSE_SHARED_BREAK_PUBLIC = "shared fixture/environment break"
# The fixed text of the evidence lines that grade a case (shared_break's
# per-case collapse line, its coverage line, and the PR-caused lines).
# gate_issue.public_evidence drops a line carrying one of these from every
# public issue body, so the lines below are built on them.
EVIDENCE_CASE_COLLAPSE = " failed all graded reps on "
EVIDENCE_CASES_EXPLAIN = "these cases explain "
EVIDENCE_PR_CAUSED = "PR-caused: "
# The fixed start of lost_pods' evidence line; the lost-pods issue body
# keeps only the lines that start with it (gate_issue.public_evidence).
EVIDENCE_LOST_PODS = "lost pods: "
CAUSE_STORM = "quota storm window {start}–{end} UTC"
CAUSE_SETUP = "setup/clone failures on {count} runs ({prs})"
CAUSE_LOST_PODS = "lost pods: {count} runs on {prs} PRs died with their build node {start}–{end} UTC"
CAUSE_FIXTURE_DRIFT = "seeded fixture drift: {roles} out of designed state on {projects} pool project(s)"
CAUSE_POOL_DRIFT = "pool drift: {findings} on {projects} pool project(s)"
CAUSE_CEILING = "delegation ceiling: {reps} repetitions on {prs} PRs ended with the worker still running {start}–{end} UTC"
# No repetition count: the cause can reach a public issue (public_cause).
CAUSE_FORGE = "forge outage: grading's GitHub reads failed on {prs} PRs {start}–{end} UTC"
CAUSE_DEADLINE_KILL = "deadline kills: {count} runs on {prs} PRs killed at the {minutes}-minute deadline with no verdict {start}–{end} UTC"
ADVICE_OUTAGE = "Don't retest yet; the failing cases share a cause. Tracking: {tracking}"
ADVICE_OUTAGE_NO_ISSUE = "no issue filed yet — file one with the presubmit-gate label"
ADVICE_STORM = "Retest after {when} UTC; runs started inside the storm lose repetitions to 429s."
ADVICE_SETUP = (
    "Retest once the setup failures stop; check the leased pool projects"
    " (stuck Helm release, image pulls) before spending another run."
)
ADVICE_LOST_PODS = (
    "The Prow build cluster lost node(s) {nodes} at {when}; {count} runs died mid-run."
    " Nothing about your change; /retest when the new jobs are progressing."
    " Cluster owner: check the node events and autorepair."
)
UNKNOWN_NODE = "(name unknown)"
ADVICE_FIXTURE_DRIFT = (
    "A red on a case that depends on {roles} from a run that leased {projects} is the fixture, not your change;"
    " retest after the daily reconcile has re-applied bench/tf/fleet there (08:30 UTC) and the scan that follows reads it healthy."
)
# A role that reads seeded-a's default-pool capacity rather than a planted
# object's shape: a re-apply changes nothing while the pool is full, so the
# advice names the pool's size instead. post_health.py and gate_issue.py carry
# the same split for the Chat message and the tracking issue.
CAPACITY_ROLES = frozenset({"default-pool-headroom"})
ADVICE_FIXTURE_CAPACITY = (
    "A red on a case that needs a pod placed on seeded-a's default pool from a run that leased {projects} is the pool running out of room, not your change;"
    " {roles} reads capacity: the pool is below the headroom margin the scan keeps for the next fixtures, a re-apply changes nothing,"
    " and the pool's size in bench/tf/fleet/main.tf (seeded_a_default) is the fix: if a size change has just merged, the postsubmit reconcile"
    " is rolling it project by project and the scans clear as it lands."
)
# Appended to the re-apply advice when a capacity role drifts beside planted
# ones, the usual shape: a pool that fills strands a fixture whose own role
# then drifts too.
ADVICE_FIXTURE_CAPACITY_MIXED = (
    " {roles} beside them reads capacity: seeded-a's default pool is below the headroom margin the scan keeps for the next fixtures,"
    " a re-apply changes nothing for it, and the pool's size in bench/tf/fleet/main.tf (seeded_a_default) is its fix."
)
# Drift no re-apply clears (fixture_state.no_reapply_op, #4005): when it is
# every drift line on the incident, the advice names the real remedy per kind
# instead of the re-apply. Beside an ordinary drift the re-apply advice stands.
ADVICE_FIXTURE_NO_REAPPLY = (
    "A red on a case that depends on {roles} from a run that leased {projects} is the fixture, not your change,"
    " and no re-apply of bench/tf/fleet clears it. {remedy}"
)
FIXTURE_NO_REAPPLY_REMEDY = {
    fixture_state.OP_AGE_GATE: "{roles} reads a cluster under its age gate, which clears itself at {when}; retest after then.",
    fixture_state.OP_AHEAD_OF_CHANNEL: (
        "{roles} reads a master ahead of its release channel, which seeded_b_pin.py holds until the channel ships a newer patch of that minor;"
        " retest once a scan reads it healthy, or sooner re-create seeded-b under a lease (bench/tf/fleet/README.md)."
    ),
    fixture_state.OP_AS_SEEDED: (
        "{roles} reads the pool repository's declared-intent note as not the one provisioning seeds;"
        " the drift line names the command that prints its replacement (`gitops_note_seed_command` in scripts/verify_ci_pool_project.py); run it, then retest."
    ),
}
ADVICE_POOL_DRIFT = (
    "A 403 or a missing-resource red from a run that leased {projects} is the pool project's shape, not your change"
    " ({findings}); retest once the pool owner has run the repair, which pool-state.json names per project for every named finding."
)
# The same condition when every firing finding is one a leased run passes
# with (pool_state.passes_leases): the pool is drifted and the repair is the
# pool owner's as before, but no red on a pull request is the pool's.
ADVICE_POOL_DRIFT_SILENT = (
    "No run reds from {findings} on {projects}: an install there passes its lease with that gap,"
    " so a 403 or a missing-resource red on one of them is your change's to read, not the pool's."
    " The pool owner's repair is in pool-state.json per project; nothing on your side waits for it."
)
# Appended when loud and silent findings fire together: ADVICE_POOL_DRIFT then
# names only the loud ones and the projects they are on.
ADVICE_POOL_DRIFT_SILENT_TAIL = (
    " {findings} reds no run: an install passes its lease with that gap, so a red on a project with only that finding is yours to read."
)
# Appended when a lease-silent finding is one that still reds a nightly drift
# case (pool_state.reds_nightly_drift_case): no pull request's run reds on it,
# but the nightly does.
ADVICE_POOL_DRIFT_NIGHTLY_TAIL = (
    " A nightly drift case on a project with {findings} does red: it publishes to the drift topic and reads its subscription itself."
)
ADVICE_CEILING = (
    "Retest once workers are finishing again; those runs read NOT EVALUATED, not red."
    " platform-agent-gateway.log in a run's artifacts says whether the dispatcher stalled (#1879) or 429s starved the workers."
)
ADVICE_FORGE = (
    "Retest once the GitHub App's hourly rate limit has reset; grading could not read GitHub, so those runs say nothing"
    " about your change. The evals repositories of a shard share one App installation's budget (#6105)."
)
ADVICE_DEADLINE_KILL = (
    "Don't retest; runs are being killed at the {minutes}-minute deadline before anything is graded,"
    " so nothing can pass. Tracking: {tracking}"
)
ADVICE_RECOVERING = (
    "The condition has cleared; a retest is reasonable. GREEN is reported"
    " after {count} consecutive green runs on distinct PRs."
)
# Leaving a deadline-kill outage: a verdict either way proves the gate grades
# (`recovered`); the evidence line names the bar with recovery_bar().
RECOVERY_BAR_GREEN = "green runs"
RECOVERY_BAR_VERDICT = "runs with a verdict"
ADVICE_RECOVERING_VERDICT = (
    "The condition has cleared; a retest is reasonable. GREEN is reported once"
    " the newest {count} runs with a verdict, green or red, are on distinct PRs"
    " and all finished after the last kill."
)
ADVICE_STALE = "data.json last refreshed {generated_at} ({age} ago); the dashboard refresh is stalled and this state is that old."
ADVICE_GREEN = ""

# Replay defaults.
REPLAY_STEP = timedelta(minutes=30)
STEP_RE = re.compile(r"(\d+)([mh])")
# --data and --out read and write gzip when the name says so: the replay
# fixture is a week of real data.json, ten times smaller compressed.
GZIP_SUFFIX = ".gz"
# How many characters of a repetition's reason the fixture trimmer keeps:
# every phrase STORM_REASON_RE and REPLAY_ERROR_RE matches sits inside the
# first 128 characters of the harness's phrasings, and the dashboard keeps 300.
# A graded reason's expectation list that this trim cuts off is dropped to the end
# by storm_text, so a cut list still reads as what the case wrote.
TRIM_REASON_CHARS = 128
# The optional run fields (SCHEMA.md) the trimmer carries when the source has
# them; absent stays absent: how the build ended, and the eval's own verdict,
# which is what tells a deadline kill from a long red.
ENDED_FIELDS = ("has_build_log", "pod_phase", "pod_node", "pod_last_event", "merge_conflict", "eval_verdict")
# The suite's own verdict (SCHEMA.md, `eval_outcome`): kept by --trim so a
# fixture cut from a data.json holding a not-evaluated run replays as one.
SUITE_FIELDS = ("eval_outcome", "not_evaluated")

UTC = timezone.utc


# --------------------------------------------------------------------------- #
# Reading data.json
# --------------------------------------------------------------------------- #


def public_cause(health_doc: dict) -> str:
    """``health["cause"]`` as a public text may carry it: a shared break
    names no case (CAUSE_SHARED_BREAK_PUBLIC); every other cause as is."""
    if health_doc.get("condition") == SHARED_BREAK:
        return CAUSE_SHARED_BREAK_PUBLIC
    return health_doc.get("cause") or CAUSE_SHARED_BREAK_PUBLIC


def parse_iso(value) -> datetime | None:
    """ISO 8601 to an aware UTC datetime; None for anything unparseable."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat(timespec="seconds") if value else None


def hhmm(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%H:%M")


def reader_clock(value: datetime | None) -> str:
    """"10:05 AM ET": the time on the reader's clock, as post_health.py's
    `clock` writes it; "?" for none."""
    if not value:
        return "?"
    local = value.astimezone(READER_TZ)
    return f"{local.hour % NOON or NOON}:{local.minute:02d} {'AM' if local.hour < NOON else 'PM'} {READER_TZ_LABEL}"


# The note a stored-report miss appends to its reason: the finding ids the stored
# document held (bench/kube_agents_bench/verifiers.py stored_ids_note). The ids are
# eval-fleet resource names, and one can hold a phrase the patterns below read as
# the harness's own wording (`deployment-rate-limiter` and `rate.?limit`). So those
# patterns read the reason with the note taken out, closed or cut off by a trim.
STORED_IDS_NOTE_RE = re.compile(r" \((?:its finding ids: [^)]*|its document holds no finding)(?:\)|$)")


# What the storm wording is read in: the reason without a stored-report miss's id
# note, and, for a graded reason (one that opens with the score), without the parts
# a case wrote. The scorer joins failed checks as `<check>: <reason>` with "; ", and
# the report and ledger verifiers join their parts with "; "
# (bench/kube_agents_bench/scoring.py, verifiers.py). At each clause start (the
# detail's start, or a "; " outside any quoted literal) this drops the check's name,
# then an expectation list after one of the labels below: the report verifier's
# `<label> the report: [...]`, or the ledger verifier's `<label> <surface>: [...]`,
# with the quoted check slugs in its surface. A case can expect storm wording
# (`rate-limit-per-minute`, a check named `apiserver-429-rate-limit`), which is not
# a storm (#9554). Nothing else is dropped: what a verifier echoes of the agent's own
# output stays, so a reply that relays a model's 429 still reads as one. Other verifiers
# that quote a case's expectations under other wording (stored-report id phrases,
# worker-command patterns, the scorer's not-applicable check list) aren't covered
# here; #9885 has the scorer mark those spans instead. A
# literal a trim cut off runs to the end. One that is closed but doesn't parse is
# left in, so the storm stays visible, and EXPECTATION_PARSE_FAILURES counts it.
GRADED_REASON_RE = re.compile(r"^VerificationCorrectness=\S+ \(floor [^)]*\) -- ")
# A failed check is named by its case entry: lowercase, as every shipped entry name is.
CHECK_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._@\[\]-]*: ")
CUT_CHECK_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._@\[\]-]*")
EXPECTATION_LABELS = (
    "required phrases absent from ",
    "forbidden phrases present in ",
    "forbidden patterns matched in ",
    "required patterns absent from ",
    "none of the alternative phrasings present",
    "none of the alternative patterns matched",
)
EXPECTATION_PARSE_FAILURES = {"count": 0}


def _literal_end(text: str, start: int) -> int | None:
    """Where the Python literal at `start` ends (exclusive): a list when it opens with `[`,
    else one string. None when the text ends first (a trim cut it)."""
    opener, depth, quote, i = text[start], 0, None, start
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
                if opener != "[":
                    return i + 1
        elif ch in "'\"":
            quote = ch
        elif opener == "[" and ch == "[":
            depth += 1
        elif opener == "[" and ch == "]":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def _opens_literal(text: str, i: int) -> bool:
    """Whether the quote at `i` opens a Python literal. repr() output in a reason follows a
    space, `[`, `,` or `: `; a quote after a letter or digit is an apostrophe in prose
    (`agent's`, `didn't`, a ledger surface's `<slug>'s block`)."""
    return text[i] in "'\"" and (i == 0 or not text[i - 1].isalnum())


def _next_clause(text: str, at: int) -> int | None:
    """The start of the clause after `at`: past the next "; " outside a quoted literal."""
    i = at
    while i < len(text):
        if _opens_literal(text, i):
            end = _literal_end(text, i)
            if end is None:
                return None
            i = end
            continue
        if text.startswith("; ", i):
            return i + 2
        i += 1
    return None


def _expectation_spans(text: str, at: int) -> tuple[list[tuple[int, int]], int | None]:
    """The spans a case wrote in the clause at `at`, and where the clause's literals end."""
    spans = []
    name = CHECK_NAME_RE.match(text, at)
    if name:
        spans.append((at, name.end() - 2))
        at = name.end()
    elif CUT_CHECK_NAME_RE.fullmatch(text, at):
        # A check name a trim cut before its ": ".
        spans.append((at, len(text)))
        return spans, None
    label = next((lab for lab in EXPECTATION_LABELS if text.startswith(lab, at)), None)
    if label is None:
        return spans, at
    i = at + len(label)
    while i < len(text) and not text.startswith(": [", i):
        if text[i] == ";":
            return spans, i
        if _opens_literal(text, i):
            end = _literal_end(text, i)
            if end is None:
                spans.append((i, len(text)))
                return spans, None
            spans.append((i, end))
            i = end
            continue
        i += 1
    if i >= len(text):
        return spans, None
    start = i + 2
    end = _literal_end(text, start)
    if end is None:
        spans.append((start, len(text)))
        return spans, None
    try:
        value = ast.literal_eval(text[start:end])
    except Exception:
        value = None
    if not isinstance(value, list):
        EXPECTATION_PARSE_FAILURES["count"] += 1
        return spans, end
    spans.append((start, end))
    return spans, end


def _drop_expectations(text: str, detail: int) -> str:
    spans: list[tuple[int, int]] = []
    at: int | None = detail
    while at is not None and at < len(text):
        found, cursor = _expectation_spans(text, at)
        spans.extend(found)
        at = None if cursor is None else _next_clause(text, cursor)
    for start, end in sorted(spans, reverse=True):
        text = text[:start] + "''" + text[end:]
    return text


def storm_text(reason: str) -> str:
    text = STORED_IDS_NOTE_RE.sub("", reason)
    graded = GRADED_REASON_RE.match(text)
    return _drop_expectations(text, graded.end()) if graded else text


def rep_kind(rep: dict) -> str:
    """pass | fail | storm | ceiling | fixture | forge | dependent for one repetition.

    `storm` is what the harness could not grade: an `infra` verdict, or a
    `fail` whose reason is one of the never-ran phrasings (graded `fail`
    before #1184, classified `infra` after it -- the text is the same).
    The other kinds are the markers above, read before the storm's
    fallthrough, as classify.py reads them.
    A harness-declared replay error (#2328) is a graded fail, not a storm. The storm wording is read in storm_text(reason), without a graded reason's expectation literals (#9554).
    """
    result = rep.get("result")
    if result == REP_RESULT_PASS:
        return REP_PASS
    reason = rep.get("reason") or ""
    # First among the infra kinds, as in classify.py: the marker leads.
    if result == REP_RESULT_INFRA and reason.startswith(NOT_INDEPENDENT_MARKER):
        return REP_DEPENDENT
    if DELEGATION_CEILING_MARKER in reason:
        return REP_CEILING
    if result == REP_RESULT_INFRA and FIXTURE_DRIFT_MARKER in reason:
        return REP_FIXTURE
    if result == REP_RESULT_INFRA and reason.startswith(FORGE_UNAVAILABLE_MARKER):
        return REP_FORGE
    if result != REP_RESULT_INFRA and reason.startswith(FORGE_SAFEGUARD_MARKER):
        return REP_FORGE
    if result != REP_RESULT_INFRA and "KUBE_AGENTS_INFRA_FAILURE" not in reason and REPLAY_ERROR_RE.search(STORED_IDS_NOTE_RE.sub("", reason)):
        return REP_FAIL
    if result == REP_RESULT_INFRA:
        return REP_STORM
    if RUNG_2_ERRORED_PHRASE in reason:
        return REP_FAIL
    if STORM_REASON_RE.search(storm_text(reason)):
        return REP_STORM
    return REP_FAIL


def storm_cause(rep: dict) -> str:
    """A storm repetition's own words for how it died: the reason with the
    scorer's wrapper and the harness's "task <id> ended <terminal>: " prefix
    peeled, the task, card and session ids and the conversation key reduced to
    placeholders, cut
    before the "(reason:" echo, scrubbed (periodics.quotable) and cut at
    STORM_CAUSE_MAX_CHARS on a word boundary. "" when the record has no words
    (no reason, or the scorer's "no reason given")."""
    reason = str(rep.get("reason") or "")
    wrapper = SCORER_INFRA_WRAPPER_RE.match(reason)
    detail = reason[wrapper.end() :] if wrapper else reason
    text = HARNESS_TERMINAL_PREFIX_RE.sub("", detail, count=1)
    text = HARNESS_TASK_ID_RE.sub(HARNESS_TASK_ID_FORM, text)
    text = KANBAN_CARD_ID_RE.sub(KANBAN_CARD_ID_FORM, text)
    text = HERMES_SESSION_ID_RE.sub(HERMES_SESSION_ID_FORM, text)
    text = HARNESS_CONVERSATION_KEY_RE.sub(HARNESS_CONVERSATION_KEY_FORM, text)
    whole = STORM_CAUSE_STOP not in text
    text = text.split(STORM_CAUSE_STOP, 1)[0]
    # The collector's 300-character cut can land inside the echo: a trailing
    # " (rea" is the echo's head, not words.
    tail = text.rfind(STORM_CAUSE_STOP[:2])
    if tail != -1 and ")" not in text[tail:] and STORM_CAUSE_STOP[2:].startswith(text[tail + 2 :]):
        text = text[:tail]
        whole = False
    text = text.strip()
    if text.rstrip(")") == SCORER_NO_DETAIL:
        return ""
    # The wrapper's own close, when the wrapper opened one and the collector's
    # cut did not take it: the one ")" more than the detail opened.
    wrapper_closed = bool(
        wrapper
        and wrapper.group(0).endswith(SCORER_WRAPPER_OPEN)
        and text.endswith(SCORER_WRAPPER_CLOSE)
        and text.count(SCORER_WRAPPER_CLOSE) > text.count(SCORER_WRAPPER_OPEN)
    )
    if wrapper_closed:
        text = text[: -len(SCORER_WRAPPER_CLOSE)]
    # The collector keeps collect.REP_REASON_MAX_CHARS of the reason. A cut
    # that lands in the words leaves a bare fragment, and in the run id an
    # unreduced one: the cut word goes and the ellipsis says so. A reason at
    # the cap that still carries the wrapper's close is whole.
    cut_by_collector = len(reason) >= collect.REP_REASON_MAX_CHARS and whole and bool(text) and not wrapper_closed
    text = periodics.quotable(text)
    if len(text) > STORM_CAUSE_MAX_CHARS:
        head = text[:STORM_CAUSE_MAX_CHARS]
        text = (head[: head.rfind(" ")] if " " in head else head).rstrip() + STORM_CAUSE_ELLIPSIS
    elif cut_by_collector:
        text = (text[: text.rfind(" ")] if " " in text else text).rstrip() + STORM_CAUSE_ELLIPSIS
    return text


class Task:
    __slots__ = ("ceilings", "dependents", "fails", "fixtures", "forges", "name", "passes", "safeguards", "storm_causes", "storms")

    def __init__(self, task: dict):
        self.name = task.get("name") or ""
        self.passes = self.fails = self.storms = self.ceilings = self.fixtures = self.forges = self.dependents = 0
        # The forge reps that are rung-2 blocks (FORGE_SAFEGUARD_MARKER), not
        # `infra` ones: each reds the run without being graded.
        self.safeguards = 0
        # Each storm repetition's own words, counted (storm_cause).
        self.storm_causes: Counter = Counter()
        reps = task.get("reps")
        if reps is None:
            # No per-rep detail (SCHEMA.md: absence means unknown); the
            # task's single result stands in for one repetition.
            reps = [{"result": task.get("result"), "reason": None}]
        for rep in reps:
            kind = rep_kind(rep)
            if kind == REP_PASS:
                self.passes += 1
            elif kind == REP_STORM:
                self.storms += 1
                cause = storm_cause(rep)
                if cause:
                    self.storm_causes[cause] += 1
            elif kind == REP_CEILING:
                self.ceilings += 1
            elif kind == REP_FIXTURE:
                self.fixtures += 1
            elif kind == REP_FORGE:
                self.forges += 1
                if str(rep.get("result") or "").lower() != REP_RESULT_INFRA:
                    self.safeguards += 1
            elif kind == REP_DEPENDENT:
                self.dependents += 1
            else:
                self.fails += 1

    @property
    def collapsed(self) -> bool:
        """Failed every repetition the harness graded (rung 4's shape)."""
        return self.fails > 0 and self.passes == 0

    @property
    def graded(self) -> int:
        return self.passes + self.fails


class Run:
    __slots__ = ("base_sha", "build_id", "duration", "eval_verdict", "eval_verdict_recorded", "finished", "gcs_base", "has_build_log", "merge_conflict", "not_evaluated", "not_evaluated_cases", "pod_last_event", "pod_node", "pr", "result", "started", "tasks")

    def __init__(self, run: dict):
        self.build_id = str(run.get("build_id") or "")
        self.pr = run.get("pr")
        # The build directory the run was read from (SCHEMA.md, optional):
        # the comment's build link follows it. Absent on older documents.
        self.gcs_base = run.get("gcs_base") if isinstance(run.get("gcs_base"), str) else None
        # The main commit the run was built on (SCHEMA.md, optional): rule 4
        # compares a PR's red with passes on the same base. Absent is unknown.
        self.base_sha = run.get("base_sha") if isinstance(run.get("base_sha"), str) else None
        self.started = parse_iso(run.get("started"))
        self.finished = parse_iso(run.get("finished"))
        # SCHEMA.md promises SUCCESS|FAILURE|ABORTED verbatim; Prow has also
        # written lowercase `failure` (six zero-task runs on 2026-09-05).
        self.result = (run.get("result") or "").upper()
        seconds = run.get("duration_s")
        self.duration = timedelta(seconds=seconds) if isinstance(seconds, (int, float)) else None
        self.tasks = [Task(task) for task in run.get("tasks") or []]
        # How the build ended (SCHEMA.md, optional run fields). Absent means
        # unknown -- a document written before the collector recorded it --
        # and unknown never makes a lost pod.
        self.has_build_log = run.get("has_build_log") if isinstance(run.get("has_build_log"), bool) else None
        self.pod_node = run.get("pod_node") if isinstance(run.get("pod_node"), str) else None
        self.pod_last_event = run.get("pod_last_event") if isinstance(run.get("pod_last_event"), str) else None
        # True when clonerefs could not merge the pull request into its base.
        # Unknown stays a setup death: a document written before the collector
        # recorded the field must keep reading the way it did.
        self.merge_conflict = run.get("merge_conflict") if isinstance(run.get("merge_conflict"), bool) else None
        # The eval loop's own verdict (SCHEMA.md, optional): None when the
        # run never reached one, which a deadline kill never does. A document
        # without the key is unknown, not "no verdict": it never makes a kill.
        self.eval_verdict = run.get("eval_verdict") if isinstance(run.get("eval_verdict"), str) else None
        self.eval_verdict_recorded = "eval_verdict" in run
        # True when the suite's own verdict said the run could not be
        # evaluated (SCHEMA.md, `eval_outcome`), with the case ids it named.
        # Absent reads as a run the suite graded, as every record did before
        # the field existed. Keyed on Prow's FAILURE like the other shapes
        # below: the suite prints its line minutes before the job ends, so a
        # build Prow aborted in that tail carries the field and is an abort.
        self.not_evaluated = self.result == RUN_FAILURE and run.get("eval_outcome") == EVAL_OUTCOME_NOT_EVALUATED
        named = run.get("not_evaluated")
        self.not_evaluated_cases = [str(c) for c in named if isinstance(c, str)] if isinstance(named, list) else []

    @property
    def full(self) -> bool:
        return bool(self.tasks)

    @property
    def wall_clock(self) -> timedelta | None:
        if self.started and self.finished and self.finished >= self.started:
            return self.finished - self.started
        return self.duration

    @property
    def storm_reps(self) -> int:
        return sum(task.storms for task in self.tasks)

    def storm_causes(self) -> Counter:
        """The run's storm repetitions' own words, counted across its cases."""
        causes: Counter = Counter()
        for task in self.tasks:
            causes.update(task.storm_causes)
        return causes

    @property
    def ceiling_reps(self) -> int:
        return sum(task.ceilings for task in self.tasks)

    @property
    def forge_reps(self) -> int:
        return sum(task.forges for task in self.tasks)

    @property
    def dependent_reps(self) -> int:
        """Repetitions marked not independent of an earlier one (#4658)."""
        return sum(task.dependents for task in self.tasks)

    @property
    def safeguard_reps(self) -> int:
        """The forge reps that red the run: rung-2 safeguard blocks."""
        return sum(task.safeguards for task in self.tasks)

    @property
    def total_reps(self) -> int:
        return sum(
            task.passes + task.fails + task.storms + task.ceilings + task.fixtures + task.forges + task.dependents
            for task in self.tasks
        )

    @property
    def lost_pod(self) -> bool:
        """Rule 3b's unit: died with its build node, whatever its duration."""
        return (
            not self.tasks
            and self.result == RUN_FAILURE
            and (self.pod_last_event == POD_EVENT_NODE_NOT_READY or self.has_build_log is False)
        )

    @property
    def setup_death(self) -> bool:
        """Rule 3's unit. A conflicted merge leaves the same shape and is not
        one: the fix is the author's rebase, so it is neither an outage nor a
        reason to retest (#1608)."""
        return (
            not self.tasks
            and self.result == RUN_FAILURE
            and not self.lost_pod
            and self.merge_conflict is not True
            and self.duration is not None
            and self.duration < SETUP_DEATH_MAX_DURATION
        )

    @property
    def deadline_kill(self) -> bool:
        """Rule 3d's unit: Prow's deadline ended it, not the eval."""
        return (
            self.result == RUN_FAILURE
            and self.eval_verdict_recorded
            and self.eval_verdict is None
            and not self.lost_pod
            and self.merge_conflict is not True
            and self.duration is not None
            and self.duration >= PROW_JOB_TIMEOUT - DEADLINE_KILL_MARGIN
        )

    @property
    def has_verdict(self) -> bool:
        """Reached a verdict, which is what proves the gate grades: the
        eval's own, or -- only for a document written before `eval_verdict`
        existed, which is never a kill -- a concluded run. Either way at
        least one repetition has to have been graded: NOT EVALUATED records
        as RED (SCHEMA.md; the collector reads the `Failed` word), and a red
        whose every repetition was lost to infrastructure graded nothing. A
        recorded null is no verdict whatever the run carries: the harness
        died after some cases and before its line."""
        graded = any(task.graded for task in self.tasks)
        if self.eval_verdict is not None:
            return graded
        return not self.eval_verdict_recorded and self.result in (RUN_SUCCESS, RUN_FAILURE) and graded

    def collapsed_cases(self) -> set[str]:
        return {task.name for task in self.tasks if task.collapsed}

    def graded_reps(self, case: str) -> int:
        """How many of `case`'s repetitions this run graded (pass or fail)."""
        return sum(task.graded for task in self.tasks if task.name == case)

    def passing_cases(self) -> set[str]:
        return {task.name for task in self.tasks if task.passes > 0}


def load_runs(data: dict) -> list[Run]:
    """Every presubmit run with a finish time, oldest finish first.

    The nightly periodic's runs (SCHEMA.md: runs[].tier) never reach a rule
    or a metric here: the gate is the presubmit, a nightly has no pull
    request to count towards a distinct-PR floor, and a nightly collapsing
    is a case's record, not a gate incident.
    """
    runs = [Run(run) for run in tiers.presubmit_runs(data.get("runs"))]
    return sorted((run for run in runs if run.finished), key=lambda run: run.finished)


# --------------------------------------------------------------------------- #
# The roster
# --------------------------------------------------------------------------- #


class Roster:
    """Which cases were admitted when.

    `eras` is a list of (since, admitted) oldest first; `since` None means
    "from the beginning". `at(t)` returns the roster in force at time t --
    the latest era whose `since` is not after t, or the empty set before the
    first dated era. A run is judged by the roster at its start, because a
    presubmit runs branch code that was merged with main around then.
    """

    def __init__(self, eras: list[tuple[datetime | None, frozenset[str]]]):
        self.eras = sorted(eras, key=lambda era: era[0] or datetime.min.replace(tzinfo=UTC))

    @classmethod
    def fixed(cls, admitted) -> Roster:
        return cls([(None, frozenset(admitted))])

    @classmethod
    def from_history(cls, history: list[dict]) -> Roster:
        eras = []
        for entry in history:
            eras.append((parse_iso(entry.get("since")), frozenset(entry.get("admitted") or [])))
        return cls(eras)

    @classmethod
    def from_file(cls, path: pathlib.Path = BLOCKING_ROSTER_FILE) -> Roster:
        """The roster in hack/eval/blocking-roster.txt (one id per line)."""
        admitted = eval_rosters.parse_blocking_roster(path.read_text())
        if not admitted:
            raise SystemExit(f"ERROR: no blocking roster found in {path}")
        return cls.fixed(admitted)

    @classmethod
    def from_script_text(cls, text: str) -> Roster:
        """The roster of a pre-2026-09-15 hack/ci-eval-pr.sh, for an era in
        roster history: hand it `git show <commit>:hack/ci-eval-pr.sh`."""
        try:
            return cls.fixed(eval_rosters.parse_script_roster(text))
        except ValueError as exc:
            raise SystemExit(f"ERROR: {exc}") from exc

    def at(self, when: datetime | None) -> frozenset[str]:
        current: frozenset[str] = frozenset()
        for since, admitted in self.eras:
            if since is None or (when is not None and since <= when):
                current = admitted
            else:
                break
        return current

    @property
    def current(self) -> frozenset[str]:
        return self.eras[-1][1] if self.eras else frozenset()


# --------------------------------------------------------------------------- #
# The rules
# --------------------------------------------------------------------------- #


def _prs(runs) -> list:
    """Distinct pull-request numbers, ascending, None dropped."""
    return sorted({run.pr for run in runs if run.pr is not None})


def _pr_list(prs) -> str:
    shown = ", ".join(f"#{pr}" for pr in prs[:EVIDENCE_MAX_PRS])
    extra = len(prs) - EVIDENCE_MAX_PRS
    return f"{shown} and {extra} more" if extra > 0 else shown


def _in_window(runs, now: datetime, window: timedelta):
    return [run for run in runs if now - window < run.finished <= now]


def pr_caused_path(case: str, runs, population) -> tuple[str | None, list, list]:
    """Rule 4 for one case: `runs` are the runs that collapsed it, all of one
    pull request or the case is nobody's (a thin record on a second pull
    request still makes it nobody's). It is that pull request's when the
    evidence rules out a flake and a moving main: the case passed on another
    pull request's run built on the same main commit (PR_CAUSED_SAME_BASE,
    with those runs), or it failed on PR_CAUSED_MIN_RUNS of the pull request's
    runs (a retest counts) while passing on another pull request
    (PR_CAUSED_REPEATED, with the passing runs). Only runs whose record of the
    case is thick enough (PR_CAUSED_MIN_GRADED_REPS) count, and they come back
    third. One red run and no same-base pass says nothing: (None, [], [])."""
    prs = _prs(runs)
    if len(prs) != 1:
        return None, [], []
    solid = [run for run in runs if run.graded_reps(case) >= PR_CAUSED_MIN_GRADED_REPS]
    elsewhere = [run for run in population if case in run.passing_cases() and run.pr != prs[0]]
    if not solid or not elsewhere:
        return None, [], []
    bases = {run.base_sha for run in solid if run.base_sha}
    same_base = [run for run in elsewhere if run.base_sha and run.base_sha in bases]
    if same_base:
        return PR_CAUSED_SAME_BASE, same_base, solid
    if len({run.build_id for run in solid}) >= PR_CAUSED_MIN_RUNS:
        return PR_CAUSED_REPEATED, elsewhere, solid
    return None, [], []


def shared_break(full_runs, now: datetime, roster: Roster) -> dict:
    """Rule 1. Returns {fires, cases, evidence, pr_caused, signature_runs}."""
    window = _in_window(full_runs, now, SHARED_BREAK_WINDOW)
    collapses: dict[str, list] = {}
    for run in window:
        admitted = roster.at(run.started or run.finished)
        for case in run.collapsed_cases():
            if case in admitted:
                collapses.setdefault(case, []).append(run)

    cases = sorted(
        case
        for case, runs in collapses.items()
        if len(runs) >= SHARED_BREAK_MIN_RUNS and len(_prs(runs)) >= SHARED_BREAK_MIN_PRS
    )
    # Rule 4 (pr_caused_path): a case failing on exactly one pull request is
    # that pull request's, and carries no state.
    pr_caused, pr_caused_latest = [], []
    for case, runs in sorted(collapses.items()):
        path, others, solid = pr_caused_path(case, runs, window)
        if path == PR_CAUSED_SAME_BASE:
            pr_caused.append(
                f"{EVIDENCE_PR_CAUSED}{case} failing only on #{_prs(runs)[0]} (passing on {len(_prs(others))} other PRs built on the same main commit)"
            )
        elif path == PR_CAUSED_REPEATED:
            pr_caused.append(
                f"{EVIDENCE_PR_CAUSED}{case} failing on {len(solid)} runs of #{_prs(runs)[0]} (passing on {len(_prs(others))} other PRs)"
            )
        if path is not None:
            pr_caused_latest.append(max(run.finished for run in solid))

    concluded = [run for run in window if run.result in (RUN_SUCCESS, RUN_FAILURE)]
    reds = [run for run in concluded if run.result == RUN_FAILURE]
    covered = [run for run in reds if run.collapsed_cases() & set(cases)]
    fires = (
        bool(cases)
        and bool(reds)
        and len(covered) / len(reds) >= SHARED_BREAK_MAJORITY
        and len(reds) / len(concluded) >= SHARED_BREAK_MIN_RED_SHARE
    )

    evidence = []
    for case in cases:
        runs = collapses[case]
        prs = _prs(runs)
        evidence.append(
            f"{case}{EVIDENCE_CASE_COLLAPSE}{len(runs)} runs from {len(prs)} PRs ({_pr_list(prs)})"
        )
    if cases and reds:
        hours = int(SHARED_BREAK_WINDOW.total_seconds() // 3600)
        evidence.append(
            f"{EVIDENCE_CASES_EXPLAIN}{len(covered)} of {len(reds)} red runs"
            f" ({len(reds)} of {len(concluded)} concluded runs red) in the last {hours}h"
        )
    return {
        "fires": fires,
        "cases": cases,
        "evidence": evidence,
        "pr_caused": pr_caused,
        # The latest finish among each line's solid runs, in the same order:
        # assess drops the lines a storm window reaches.
        "pr_caused_latest": pr_caused_latest,
        "signature_runs": {run.build_id for run in covered},
        "prs": _prs(covered),
        "runs": len(covered),
    }


def vertex_429_rate(vertex: dict | None, now: datetime, start: datetime | None, end: datetime | None) -> dict:
    """The pool's peak hourly 429 share over the hours the hit runs made their
    model calls. Returns {read, peak, requests, hour_end, reason}: `read` False
    (with the reason) when there is no fresh reading to judge on."""
    out = {"read": False, "peak": None, "requests": 0, "hour_end": None, "reason": None, "read_at": None, "projects_read": 0, "projects_failed": 0}
    if not isinstance(vertex, dict):
        out["reason"] = "no Vertex 429 reading"
        return out
    read_at = parse_iso(vertex.get("read_at"))
    errors = vertex.get("errors") if isinstance(vertex.get("errors"), dict) else {}
    out.update({"read_at": iso(read_at), "projects_read": len(vertex.get("read") or []), "projects_failed": len(errors)})
    if read_at is None or now - read_at > VERTEX_429_MAX_AGE:
        out["reason"] = f"the Vertex 429 reading is {'of unknown age' if read_at is None else 'stale'}"
        return out
    if not vertex.get("read"):
        sample = next(iter(errors.values()), "")
        out["reason"] = f"the Vertex 429 reading covered no project ({sample})" if sample else "the Vertex 429 reading covered no project"
        return out
    # The reading must reach the hours the hit runs spent on their calls: a
    # run finishes hours after the burst that killed it, and a reading that
    # starts after the burst reads its quiet aftermath as "no storm".
    covers_from, covers_to = parse_iso(vertex.get("window_start")), parse_iso(vertex.get("window_end"))
    short_at_start = start is not None and (covers_from is None or covers_from > start - STORM_429_LOOKBACK)
    short_at_end = end is not None and (covers_to is None or covers_to < end - STORM_429_READ_SLACK)
    if short_at_start or short_at_end:
        span = f"{hhmm(covers_from) if covers_from else '?'}–{hhmm(covers_to) if covers_to else '?'} UTC"
        out["reason"] = f"the Vertex 429 reading ({span}) does not cover the hours the hit runs spent on their calls"
        return out
    buckets = []
    for bucket in vertex.get("buckets") or []:
        at = parse_iso(bucket.get("end")) if isinstance(bucket, dict) else None
        if at is not None and (start is None or at >= start - STORM_429_LOOKBACK) and (end is None or at <= end):
            buckets.append((at, int(bucket.get("requests") or 0), int(bucket.get("429") or 0)))
    best = None
    for at, _, _ in buckets:
        hour = [(r, h) for b_at, r, h in buckets if at - STORM_429_HOUR < b_at <= at]
        requests, limited = sum(r for r, _ in hour), sum(h for _, h in hour)
        if requests >= STORM_429_MIN_REQUESTS and (best is None or limited / requests > best[0]):
            best = (limited / requests, requests, at)
    if best is None:
        out["reason"] = f"fewer than {STORM_429_MIN_REQUESTS} Vertex calls in any hour of the window"
        return out
    out.update({"read": True, "peak": best[0], "requests": best[1], "hour_end": best[2]})
    return out


def storm(full_runs, now: datetime, vertex: dict | None = None) -> dict:
    """Rule 2. Returns {fires, reps, prs, start, end, evidence, signature_runs,
    runs, rate}. With a fresh Vertex 429 reading (`vertex`), the reps alone
    are not a storm: the pool's peak hourly 429 share must clear
    STORM_429_MIN_RATE, else the reps are infra deaths of another kind and
    the rule does not fire. Without one the reps decide, as before, and the
    evidence says the storm is unconfirmed."""
    window = _in_window(full_runs, now, STORM_WINDOW)
    hit = [run for run in window if run.storm_reps > 0]
    reps = sum(run.storm_reps for run in hit)
    prs = _prs(hit)
    start = min((run.finished for run in hit), default=None)
    end = max((run.finished for run in hit), default=None)
    reps_fire = reps >= STORM_MIN_REPS and len(prs) >= STORM_MIN_PRS
    # Read every tick, so health.json shows whether the reading works
    # before a storm needs it; it judges only when the reps would fire.
    rate = vertex_429_rate(vertex, now, start, end)
    confirmed = rate["read"] and rate["peak"] >= STORM_429_MIN_RATE
    fires = reps_fire and (confirmed or not rate["read"])
    causes: Counter = Counter()
    for run in hit:
        causes.update(run.storm_causes())
    evidence = []
    if hit:
        line = f"quota storm: {reps} infra/empty-record reps across {len(prs)} PRs in runs finishing {hhmm(start)}–{hhmm(end)} UTC"
        # The repetitions' own words, commonest first, before any judgement.
        shown = causes.most_common(STORM_CAUSES_SHOWN)
        if shown:
            line += "; the reps say: " + ", ".join(f"{cause} ×{n}" for cause, n in shown)
            if len(causes) > len(shown):
                line += f", and {len(causes) - len(shown)} other phrasing(s)"
        if reps_fire and rate["read"]:
            share = f"{rate['peak'] * 100:.1f} % of {rate['requests']} Vertex calls in the hour to {hhmm(rate['hour_end'])} UTC"
            line += f"; the pool's peak 429 share was {share}" + ("" if confirmed else f", under the {STORM_429_MIN_RATE * 100:.0f} % a storm needs: infra deaths, not a quota storm")
        elif reps_fire:
            line += f"; unconfirmed: {rate['reason']}"
        evidence.append(line)
    return {
        "fires": fires,
        "reps_fire": reps_fire,
        "reps": reps,
        "prs": prs,
        "start": start,
        "end": end,
        "evidence": evidence if (fires or (reps_fire and rate["read"])) else [],
        "signature_runs": {run.build_id for run in hit if run.storm_reps >= STORM_RUN_SIGNATURE_REPS},
        "runs": len(hit),
        "rate": rate,
        # Every phrasing with its count, commonest first, for the incident
        # the Chat sentence reads (it names each one, short).
        "causes": [[cause, n] for cause, n in causes.most_common()],
    }


def delegation_ceiling(full_runs, now: datetime) -> dict:
    """Rule 2b. Returns {fires, reps, prs, start, end, evidence, signature_runs, runs}."""
    window = _in_window(full_runs, now, CEILING_WINDOW)
    hit = [run for run in window if run.ceiling_reps > 0]
    reps = sum(run.ceiling_reps for run in hit)
    prs = _prs(hit)
    fires = reps >= CEILING_MIN_REPS and len(prs) >= CEILING_MIN_PRS
    start = min((run.finished for run in hit), default=None)
    end = max((run.finished for run in hit), default=None)
    evidence = []
    if hit:
        evidence.append(
            f"delegation ceiling: {reps} reps across {len(prs)} PRs ended with the worker still running"
            f" in runs finishing {hhmm(start)}–{hhmm(end)} UTC; nothing graded, nothing counted against a case"
        )
    return {
        "fires": fires,
        "reps": reps,
        "prs": prs,
        "start": start,
        "end": end,
        "evidence": evidence if fires else [],
        "signature_runs": {run.build_id for run in hit if run.ceiling_reps >= CEILING_RUN_SIGNATURE_REPS},
        "runs": len(hit),
    }


def forge_outage(full_runs, now: datetime) -> dict:
    """Rule 2c. Returns {fires, reps, prs, start, end, evidence, runs}."""
    window = _in_window(full_runs, now, FORGE_WINDOW)
    hit = [run for run in window if run.forge_reps > 0]
    reps = sum(run.forge_reps for run in hit)
    prs = _prs(hit)
    fires = reps >= FORGE_MIN_REPS and len(prs) >= FORGE_MIN_PRS
    start = min((run.finished for run in hit), default=None)
    end = max((run.finished for run in hit), default=None)
    evidence = []
    if fires:
        evidence.append(
            f"forge outage: {reps} reps across {len(prs)} PRs lost their checks to a GitHub read that failed during grading"
            f" in runs finishing {hhmm(start)}–{hhmm(end)} UTC; nothing counted against a case"
        )
    return {"fires": fires, "reps": reps, "prs": prs, "start": start, "end": end, "evidence": evidence, "runs": len(hit)}


def setup_deaths(runs, now: datetime) -> dict:
    """Rule 3. Returns {fires, deaths, prs, evidence}."""
    deaths = [run for run in _in_window(runs, now, SETUP_DEATH_WINDOW) if run.setup_death]
    prs = _prs(deaths)
    fires = len(deaths) >= SETUP_DEATH_MIN and len(prs) >= SETUP_DEATH_MIN_PRS
    evidence = []
    if deaths:
        evidence.append(
            f"setup/clone failures: {len(deaths)} runs under"
            f" {int(SETUP_DEATH_MAX_DURATION.total_seconds() // 60)} min with no tasks"
            f" in the last {int(SETUP_DEATH_WINDOW.total_seconds() // 3600)}h ({_pr_list(prs)})"
        )
    return {"fires": fires, "deaths": deaths, "prs": prs, "evidence": evidence}


def deadline_kills(runs, now: datetime) -> dict:
    """Rule 3d. Returns {fires, killed, prs, start, end, evidence}."""
    killed = [run for run in _in_window(runs, now, DEADLINE_KILL_WINDOW) if run.deadline_kill]
    prs = _prs(killed)
    start = min((run.finished for run in killed), default=None)
    end = max((run.finished for run in killed), default=None)
    evidence = []
    if killed:
        evidence.append(_deadline_cause(killed, prs, start, end) + f" ({_pr_list(prs)})")
    return {
        "fires": len(killed) >= DEADLINE_KILL_MIN and len(prs) >= DEADLINE_KILL_MIN_PRS,
        "killed": killed,
        "prs": prs,
        "start": start,
        "end": end,
        "evidence": evidence,
    }


def _deadline_cause(killed, prs, start, end) -> str:
    return CAUSE_DEADLINE_KILL.format(
        count=len(killed), prs=len(prs), minutes=int(PROW_JOB_TIMEOUT.total_seconds() // 60), start=hhmm(start), end=hhmm(end)
    )


def node_counts(runs) -> dict[str, int]:
    """{node: lost pods on it}, by name; runs with no recorded node skipped."""
    counts: dict[str, int] = {}
    for run in runs:
        if run.pod_node:
            counts[run.pod_node] = counts.get(run.pod_node, 0) + 1
    return dict(sorted(counts.items()))


def node_list(nodes: dict[str, int]) -> str:
    """"…-er33 ×3, …-pe72" for the evidence and the advice."""
    if not nodes:
        return UNKNOWN_NODE
    return ", ".join(f"{name} ×{count}" if count > 1 else name for name, count in nodes.items())


def lost_pods(runs, now: datetime) -> dict:
    """Rule 3b. Returns {fires, event, lost, prs, nodes, start, end, evidence}.

    `lost` is the densest LOST_POD_SPAN of lost pods among those that
    finished inside LOST_POD_WINDOW, anchored at one of them; the newest such
    span wins a tie, so the numbers follow the latest losses. Lost pods in
    the window but outside that span are counted in the evidence only.
    """
    recent = [run for run in _in_window(runs, now, LOST_POD_WINDOW) if run.lost_pod]
    lost: list = []
    for anchor in recent:
        span = [run for run in recent if anchor.finished <= run.finished <= anchor.finished + LOST_POD_SPAN]
        if len(span) >= len(lost):
            lost = span
    prs = _prs(lost)
    nodes = node_counts(lost)
    start = min((run.finished for run in lost), default=None)
    end = max((run.finished for run in lost), default=None)
    evidence = []
    if lost:
        line = (
            f"{EVIDENCE_LOST_PODS}{len(lost)} runs on {len(prs)} PRs died with their build node"
            f" {hhmm(start)}–{hhmm(end)} UTC (nodes {node_list(nodes)}; {_pr_list(prs)})"
        )
        more = len(recent) - len(lost)
        if more > 0:
            line += f"; {more} more earlier in the last {int(LOST_POD_WINDOW.total_seconds() // 3600)}h"
        evidence.append(line)
    return {
        "fires": len(lost) >= LOST_POD_MIN,
        "event": len(lost) >= LOST_POD_EVENT_MIN,
        "lost": lost,
        "prs": prs,
        "nodes": nodes,
        "start": start,
        "end": end,
        "evidence": evidence,
    }


def _project_list(projects) -> str:
    shown = ", ".join(projects[:EVIDENCE_MAX_PROJECTS])
    extra = len(projects) - EVIDENCE_MAX_PROJECTS
    return f"{shown} and {extra} more" if extra > 0 else shown


class ScanKind:
    """One hourly scan as rule 3c/3e reads it: the module that owns its
    document, the label its evidence lines carry, and how a drifted unit
    (a fixture role, a pool finding) maps to what the scan reads per project
    (the role itself; the finding's check). Rule 6's exit asks whether a
    later scan read those same units on the incident's projects."""

    def __init__(self, module, label: str, verb: str, unit_read, widespread_fires: bool):
        self.module = module
        self.label = label
        self.verb = verb
        self.unit_read = unit_read
        # Whether one scan on FIXTURE_DRIFT_MIN_PROJECTS projects fires on its
        # own. The pool scan: a grant missing on 40 projects is fleet-wide on
        # first sight. The fleet scan: a reconcile rolling a patch in batches
        # of four holds each batch half-applied for an hour, which one scan
        # reads as drift, so only a reading repeated on the same project fires.
        self.widespread_fires = widespread_fires


FIXTURE_SCAN = ScanKind(fixture_state, FIXTURE_STATE_LABEL, "drifted on", lambda doc, project, role: role, widespread_fires=False)
POOL_SCAN = ScanKind(pool_state, POOL_STATE_LABEL, "found on", pool_state.check_of, widespread_fires=True)


def reconcile_held(pool_pressure: dict | None, scanned_at: datetime | None) -> list[str]:
    """The projects the fleet reconcile held in Boskos at a pool-pressure
    read within RECONCILE_HOLD_WINDOW of the scan: being applied, not drifted."""
    if not isinstance(pool_pressure, dict) or scanned_at is None:
        return []
    measured = parse_iso(pool_pressure.get("window_end"))
    held = pool_pressure.get(POOL_HELD_KEY)
    if measured is None or not isinstance(held, dict) or abs(scanned_at - measured) > RECONCILE_HOLD_WINDOW:
        return []
    return sorted(
        project
        for project, entry in held.items()
        if isinstance(entry, dict) and str(entry.get(POOL_HELD_OWNER_KEY) or "").startswith(RECONCILE_OWNER_PREFIX)
    )


def _scan_drift(state_doc: dict | None, now: datetime, scan: ScanKind, applying=(), previously_applying=()) -> dict:
    """Rules 3c and 3e over a scan document. Returns {fires, known, stale,
    unknown, scanned_at, roles, projects, drift, repairs, reads, current,
    read, checked, total, reason, evidence}.

    `current` is every project's drifted units this scan, firing or not;
    `roles` and `projects` are the units and projects that fire; `drift` is
    {project: {unit: [what the scan observed]}} for those and `repairs`
    {project: {unit: repair}}; `read` is {project: [what the scan could read
    there]} and `reads` the subset of it the firing units need, which is
    what rule 6's exit checks against a later scan. `passes_leases` is the
    drifted units, firing or not, a leased run passes with (the pool scan's
    LEASE_SILENT_FINDINGS; a fleet scan has none), `reds_runs` the rest, and
    `reds_runs_projects` the drifted projects one of those is on.
    """
    out = {
        "fires": False,
        "known": False,
        "stale": False,
        "unknown": False,
        "scanned_at": None,
        "unread_units": 0,
        "absent_units": 0,
        "absent_projects": 0,
        "roles": [],
        "projects": [],
        "drift": {},
        "repairs": {},
        "reads": {},
        "current": {},
        "read": {},
        "passes_leases": [],
        "reds_runs": [],
        "reds_runs_projects": [],
        "checked": 0,
        "total": 0,
        "scanned": [],
        "partial": False,
        "reason": None,
        "evidence": [],
    }
    if not isinstance(state_doc, dict):
        return out
    module = scan.module
    out["known"] = True
    scanned_at = parse_iso(state_doc.get(module.KEY_SCANNED_AT))
    out["scanned_at"] = scanned_at
    projects = state_doc.get(module.KEY_PROJECTS)
    out["total"] = len(projects) if isinstance(projects, dict) else 0
    out["scanned"] = sorted(projects) if isinstance(projects, dict) else []
    # A document a hand run wrote for a few named projects says so; a project
    # absent from it was not read, where one absent from the pool's document
    # has left the mapping.
    scope_key = getattr(module, "KEY_SCOPE", None)
    out["partial"] = bool(scope_key) and state_doc.get(scope_key) == getattr(module, "SCOPE_SELECTED", None)
    out["checked"] = module.checked_projects(state_doc)
    out["unread_units"] = module.unread_units(state_doc)
    # The fleet scan tells a fixture the stack has not planted from a read
    # that failed; the pool scan has no such state.
    out["absent_units"] = module.absent_units(state_doc) if hasattr(module, "absent_units") else 0
    out["absent_projects"] = module.absent_projects(state_doc) if hasattr(module, "absent_projects") else 0
    if scanned_at is None or now - scanned_at > FIXTURE_STATE_MAX_AGE:
        out["stale"] = True
        age = f"{int((now - scanned_at).total_seconds() // 3600)}h" if scanned_at else "of unknown age"
        out["evidence"].append(f"{scan.label} scan is {age} old (last {iso(scanned_at) or 'never'}); ignored, check the scan job")
        return out
    if out["total"] and out["checked"] == 0:
        out["unknown"] = True
        out["reason"] = module.not_checked_reason(state_doc)
        out["evidence"].append(
            f"{scan.label} scan at {hhmm(scanned_at)} UTC could check none of {out['total']} pool projects"
            + (f" ({out['reason']})" if out["reason"] else "")
        )
        return out
    current = module.drift_map(state_doc)
    previous = module.previous_drift_map(state_doc)
    out["current"] = current
    # A project under the reconcile's hold at this scan or the one before is
    # not read for firing: this scan's units are being applied, and last
    # scan's cannot make this scan's a repeat.
    out["applying"] = sorted(project for project in current if project in set(applying))
    out["applying_previous"] = sorted(set(previously_applying))
    for project in out["applying"]:
        out["evidence"].append(f"{project} is being applied by the fleet reconcile (Boskos hold near the {hhmm(scanned_at)} UTC scan); its {scan.label} reading is not counted")
    current = {project: units for project, units in current.items() if project not in set(applying)}
    previous = {project: units for project, units in previous.items() if project not in set(previously_applying)}
    passes_leases = getattr(module, "passes_leases", None)
    out["passes_leases"] = sorted(
        {unit for units in current.values() for unit in units if passes_leases is not None and passes_leases(unit)}
    )
    # The split is made here, once, and carried in the documents: the
    # advice, the Chat sentence, the digest line and the issue body read it
    # rather than each deciding which projects the 403 sentence covers.
    out["reds_runs"] = sorted({unit for units in current.values() for unit in units if unit not in out["passes_leases"]})
    out["reds_runs_projects"] = sorted(project for project, units in current.items() if any(unit in out["reds_runs"] for unit in units))
    # The checks failing per project, for the exit of a `<check>/failed`
    # unit; a fleet scan's units are its roles, so its failing set is current.
    out["failing"] = module.failing_map(state_doc) if hasattr(module, "failing_map") else current
    out["read"] = module.read_map(state_doc)
    unit_projects: dict[str, list[str]] = {}
    for project, units in current.items():
        for unit in units:
            unit_projects.setdefault(unit, []).append(project)
    firing: dict[str, list[str]] = {}
    for unit, projs in sorted(unit_projects.items()):
        repeated = [project for project in projs if unit in previous.get(project, [])]
        line = f"{unit} {scan.verb} {len(projs)} pool project(s) ({_project_list(projs)}) at the {hhmm(scanned_at)} UTC scan"
        if repeated:
            line += f", the {FIXTURE_DRIFT_CONSECUTIVE_SCANS}nd consecutive scan on {_project_list(repeated)}"
        fires = bool(repeated) or (scan.widespread_fires and len(projs) >= FIXTURE_DRIFT_MIN_PROJECTS)
        if fires:
            firing[unit] = projs
        else:
            line += "; not yet repeated or widespread" if scan.widespread_fires else "; not yet repeated"
        out["evidence"].append(line)
    if firing:
        out["fires"] = True
        out["roles"] = sorted(firing)
        out["projects"] = sorted({project for projs in firing.values() for project in projs})
        out["drift"] = {
            project: {unit: module.drift_detail(state_doc, project, unit) for unit in out["roles"] if project in firing[unit]}
            for project in out["projects"]
        }
        repair_for = getattr(module, "repair_for", None)
        if repair_for is not None:
            out["repairs"] = {
                project: {unit: repair_for(state_doc, project, unit) for unit in out["roles"] if project in firing[unit]}
                for project in out["projects"]
            }
        out["reads"] = {
            project: sorted({scan.unit_read(state_doc, project, unit) for unit in out["roles"] if project in firing[unit]})
            for project in out["projects"]
        }
    return out


def fixture_drift(state_doc: dict | None, now: datetime, applying=(), previously_applying=()) -> dict:
    """Rule 3c over fixture-state.json (see _scan_drift); `applying` are the
    projects the reconcile holds around this scan, `previously_applying`
    around the scan before (reconcile_held)."""
    return _scan_drift(state_doc, now, FIXTURE_SCAN, applying, previously_applying)


def pool_drift(state_doc: dict | None, now: datetime) -> dict:
    """Rule 3e over pool-state.json (see _scan_drift): the units are the
    verifier's finding ids, and what the scan reads per project is its
    checks, so `reads` names the check each firing finding belongs to."""
    return _scan_drift(state_doc, now, POOL_SCAN)


def percentile(values: list[float], pct: int) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = round((pct / 100) * (len(ordered) - 1))
    return ordered[index]


def pr_caused_reds(full_runs, roster: Roster) -> int:
    """Rule 4 over a set of runs, by the same test the evidence applies
    (pr_caused_path): red runs whose every collapsed admitted case is their
    pull request's own. A red with no admitted collapse (an absolute rung, an
    empty record) is not this: it is the environment's, and the digest counts
    it on the infra side."""
    collapses: dict[str, list] = {}
    for run in full_runs:
        admitted = roster.at(run.started or run.finished)
        for case in run.collapsed_cases() & admitted:
            collapses.setdefault(case, []).append(run)
    count = 0
    for run in full_runs:
        # A killed run that recorded cases (#1875) stays in the population --
        # its collapse still makes another PR's red shared -- but is never the
        # PR's own: the kill is the gate's, whatever those cases did. So does a
        # run the suite could not evaluate (SCHEMA.md, `eval_outcome`): the
        # suite certified nothing, its roster may not have counted the case
        # the dashboard's admits, and the run page and the Reds tile already
        # count it among the gate's.
        if run.result != RUN_FAILURE or run.deadline_kill or run.not_evaluated:
            continue
        mine = run.collapsed_cases() & roster.at(run.started or run.finished)
        # The run itself must be one of the case's solid runs: a thin run of
        # a pull request that also has a real collapse is still the gate's.
        if mine and all(run in pr_caused_path(case, collapses[case], full_runs)[2] for case in mine):
            count += 1
    return count


def metrics(runs, now: datetime, fixtures: dict | None, roster: Roster) -> dict:
    """Rule 5: what a GREEN report and the daily digest carry."""
    window = _in_window(runs, now, METRICS_WINDOW)
    full = [run for run in window if run.full]
    concluded = [run for run in full if run.result in (RUN_SUCCESS, RUN_FAILURE)]
    green = [run for run in concluded if run.result == RUN_SUCCESS]
    walls = [run.wall_clock.total_seconds() for run in concluded if run.wall_clock]
    reps = sum(run.total_reps for run in full)
    storm_reps = sum(run.storm_reps for run in full)
    reds = len(concluded) - len(green)
    own = pr_caused_reds(full, roster)
    deaths = sum(1 for run in window if run.setup_death)
    lost = sum(1 for run in window if run.lost_pod)
    kills = [run for run in window if run.deadline_kill]
    # A killed run that recorded cases (#1875) is already among the full
    # reds (and never among the PR's own, see pr_caused_reds).
    kills_not_counted = sum(1 for run in kills if not run.full)
    out = {
        "window_hours": int(METRICS_WINDOW.total_seconds() // 3600),
        "full_runs": len(full),
        "prs": len(_prs(full)),
        "green_runs": len(green),
        "red_runs": reds,
        # The digest's split of the reds: the pull request's own, and
        # everything else (shared breaks, storms, empty records, setup
        # deaths, lost pods, deadline kills) as "infra".
        "pr_caused_reds": own,
        "infra_reds": reds - own + deaths + lost + kills_not_counted,
        "green_rate": round(len(green) / len(concluded), 3) if concluded else None,
        "aborted_runs": sum(1 for run in window if run.result not in (RUN_SUCCESS, RUN_FAILURE)),
        "setup_deaths": deaths,
        "lost_pods": lost,
        "deadline_kills": len(kills),
        "infra_rep_rate": round(storm_reps / reps, 3) if reps else None,
        "infra_reps": storm_reps,
        # Apart from the storm's count: repetitions the harness stopped
        # watching at its delegation ceiling with the worker still running.
        "ceiling_reps": sum(run.ceiling_reps for run in full),
    }
    for pct in WALL_CLOCK_PERCENTILES:
        value = percentile(walls, pct)
        out[f"wall_clock_p{pct}_s"] = int(value) if value is not None else None
    if fixtures is not None:
        out["fixtures"] = fixtures
    return out


def slow_gate(full_runs, now: datetime, prev: dict | None) -> dict | None:
    """Rule 7: the note's numbers while the gate is slow, else None.

    `prev` is the previous tick's note (health.json's `slow`); an episode in
    progress keeps its `since` and clears at SLOW_CLEAR_FACTOR rather than
    SLOW_FACTOR. Wall clock is the run's finish minus its start, the same
    measure as the digest's p50/p90.
    """
    concluded = [
        run
        for run in full_runs
        if run.result in (RUN_SUCCESS, RUN_FAILURE) and len(run.tasks) >= SLOW_MIN_TASKS and run.wall_clock
    ]
    recent = concluded[-SLOW_RUNS:]
    if len(recent) < SLOW_RUNS or recent[0].finished <= now - SLOW_WINDOW:
        return None
    baseline = [run.wall_clock.total_seconds() for run in concluded[:-SLOW_RUNS] if run.finished > now - SLOW_BASELINE]
    if len(baseline) < SLOW_BASELINE_MIN_RUNS:
        return None
    typical = percentile(baseline, 50)
    walls = [run.wall_clock.total_seconds() for run in recent]
    median = percentile(walls, 50)
    if median < (SLOW_CLEAR_FACTOR if prev else SLOW_FACTOR) * typical:
        return None
    return {
        "since": (prev or {}).get("since") or iso(now),
        "runs": len(recent),
        "min_s": int(min(walls)),
        "median_s": int(median),
        "max_s": int(max(walls)),
        "baseline_days": SLOW_BASELINE.days,
        "baseline_runs": len(baseline),
        "baseline_p50_s": int(typical),
        "baseline_p90_s": int(percentile(baseline, 90)),
        "infra_reps": sum(run.storm_reps for run in recent),
    }


def slow_evidence(slow: dict) -> str:
    lost = f"{slow['infra_reps']} reps lost to infra" if slow["infra_reps"] else "no reps lost"
    return (
        f"slow gate: last {slow['runs']} full runs {slow['min_s'] // 60}–{slow['max_s'] // 60} min"
        f" (median {slow['median_s'] // 60}) against a {slow['baseline_days']}-day typical of"
        f" {slow['baseline_p50_s'] // 60} min (p90 {slow['baseline_p90_s'] // 60}); {lost}"
    )


def near_deadline(
    full_runs, now: datetime, prev: dict | None, non_green_end: datetime | None = None
) -> dict | None:
    """The note's numbers while runs are close to PROW_JOB_TIMEOUT, else None.

    Measures the slowest run among qualifying runs finished in the last 24h.
    A run qualifies if it finished in (now - 24h, now], has non-null wall_clock,
    has 0 storm repetitions, and either completed at least SLOW_MIN_TASKS tasks
    with SUCCESS/FAILURE or was killed at the deadline with at least one task
    recorded; a kill finished at or before the current GREEN episode began does
    not count. If the window has no qualifying runs (weekends), keeps the
    previous note unchanged.
    """
    window_start = now - NEAR_DEADLINE_WINDOW
    qualifying = [
        run
        for run in full_runs
        if run.wall_clock is not None
        and run.storm_reps == 0
        and run.finished is not None
        and window_start < run.finished <= now
        and (non_green_end is None or not run.deadline_kill or run.finished > non_green_end)
        and (
            (run.result in (RUN_SUCCESS, RUN_FAILURE) and len(run.tasks) >= SLOW_MIN_TASKS)
            or (run.deadline_kill and run.full)
        )
    ]
    if not qualifying:
        return prev

    slowest = max(qualifying, key=lambda r: r.wall_clock)
    max_s = int(slowest.wall_clock.total_seconds())
    fire_threshold_s = int((PROW_JOB_TIMEOUT - NEAR_DEADLINE_HEADROOM).total_seconds())
    clear_threshold_s = int((PROW_JOB_TIMEOUT - NEAR_DEADLINE_CLEAR_HEADROOM).total_seconds())

    if prev is not None:
        if max_s < clear_threshold_s:
            return None
    else:
        if max_s < fire_threshold_s:
            return None

    deadline_s = int(PROW_JOB_TIMEOUT.total_seconds())
    headroom_s = max(0, deadline_s - max_s)
    kills = sum(1 for r in qualifying if r.deadline_kill)

    return {
        "since": (prev or {}).get("since") or iso(now),
        "runs": len(qualifying),
        "max_s": max_s,
        "max_build": slowest.build_id,
        "deadline_s": deadline_s,
        "headroom_s": headroom_s,
        "kills": kills,
        "max_killed": slowest.deadline_kill,
    }


def near_deadline_margin(nd: dict) -> str:
    """The margin beside the slowest run for evidence and chat alert."""
    max_s = nd.get("max_s", 0)
    deadline_s = nd.get("deadline_s", int(PROW_JOB_TIMEOUT.total_seconds()))
    headroom_s = nd.get("headroom_s")
    if headroom_s is None:
        headroom_s = max(0, deadline_s - max_s)
    max_killed = bool(nd.get("max_killed", False))
    timeout_min = minutes_text(deadline_s)
    headroom_min = int(headroom_s // SECONDS_PER_MINUTE)
    overrun_min = int((max_s - deadline_s) // SECONDS_PER_MINUTE) if max_s > deadline_s else 0

    if headroom_min > 0:
        return f"{headroom_min} min under the {timeout_min}-minute Prow timeout"
    if max_killed:
        if overrun_min > 0:
            return f"{overrun_min} min past the {timeout_min}-minute Prow timeout"
        return "killed at the deadline"
    if overrun_min > 0:
        return f"{overrun_min} min past the {timeout_min}-minute Prow timeout"
    return f"at the {timeout_min}-minute Prow timeout"


def near_deadline_headroom_text(nd: dict) -> str:
    """The headroom phrase for timeline entries and daily digests."""
    max_s = nd.get("max_s", 0)
    deadline_s = nd.get("deadline_s", int(PROW_JOB_TIMEOUT.total_seconds()))
    headroom_s = nd.get("headroom_s")
    if headroom_s is None:
        headroom_s = max(0, deadline_s - max_s)
    max_killed = bool(nd.get("max_killed", False))
    headroom_min = int(headroom_s // SECONDS_PER_MINUTE)
    overrun_min = int((max_s - deadline_s) // SECONDS_PER_MINUTE) if max_s > deadline_s else 0

    if headroom_min > 0:
        return f"{headroom_min} min of headroom"
    if max_killed:
        if overrun_min > 0:
            return f"{overrun_min} min past the timeout"
        return "killed at the deadline"
    if overrun_min > 0:
        return f"{overrun_min} min past the timeout"
    return "at the timeout"


def near_deadline_evidence(nd: dict) -> str:
    max_min = minutes_text(nd.get("max_s"))
    return (
        f"close to deadline: slowest run {max_min} min in the last 24h"
        f" ({near_deadline_margin(nd)}; {nd['runs']} runs)"
    )


def _as_seconds(minutes) -> int | None:
    """pool-pressure.json reports minutes; health.json stores seconds.

    The product is what gets checked, not the input: json.loads returns both
    `1e308`, finite until multiplied, and integers no float can hold. Bools
    are a data error rather than 1 and 0, as render.is_number has it.
    """
    if not isinstance(minutes, (int, float)) or isinstance(minutes, bool):
        return None
    try:
        seconds = float(minutes) * SECONDS_PER_MINUTE
    except OverflowError:  # an int too large to be a float
        return None
    return int(seconds) if math.isfinite(seconds) else None


def _section(artifact: dict, key: str) -> dict:
    """A named object out of the artifact, `{}` when it is anything else.

    pool-pressure.json is another job's output and nothing validates its shape
    on the way in. A wrong type raises inside adjudicate, and the Actions step
    calling it has no continue-on-error, so one malformed artifact would stop
    the dashboard and the chat bot every 15 minutes until someone noticed.
    """
    value = artifact.get(key)
    return value if isinstance(value, dict) else {}


def _rows(section: dict, key: str = "days") -> list:
    """An array field, `[]` when the artifact put something else there."""
    rows = section.get(key)
    return rows if isinstance(rows, list) else []


def wait_text(seconds) -> str:
    """A measured wait: "24s" below a minute, "22 min" above. Whole minutes
    would print an ordinary 24-second wait as "0 min". post_health imports it
    so the chat message and the evidence line agree."""
    if seconds is None:
        return "?"
    return f"{int(seconds)}s" if seconds < SECONDS_PER_MINUTE else f"{seconds // SECONDS_PER_MINUTE} min"


def minutes_text(seconds) -> str:
    """A threshold, which the runbook always states in whole minutes.

    post_health imports it, as it does wait_text, so the chat message and the
    evidence line cannot drift.
    """
    return "?" if seconds is None else str(int(seconds // SECONDS_PER_MINUTE))


def _longest_wait_s(queue: dict) -> int | None:
    """The longest current wait for a project, or None if Deck was not read.

    None and zero say different things -- "we cannot tell" against "nothing is
    waiting" -- and the message gate treats them differently. A figure over
    POOL_MAX_WAIT is dropped like an unparseable one: it costs its own run,
    not the tick that would otherwise date a backlog from it and raise.
    """
    if not queue.get("read"):
        return None
    cap = int(POOL_MAX_WAIT.total_seconds())
    waits = [_as_seconds(run.get("minutes")) for run in _rows(queue, "waiting_runs") if isinstance(run, dict)]
    return max([w for w in waits if w is not None and w <= cap], default=0)


def _over_limit(row: dict, thresholds: dict) -> bool:
    """Whether a stretch's own percentiles are over either limit.

    `days[]` rows carry the periodic's `breached` flag; the recent block does
    not, because it is evidence and never a verdict. Strict `>` and either
    half, as `DayRow.breached` compares. False when a limit is missing: the
    question cannot be answered, and the periodic's own flagged day can.
    """
    limits = (_as_seconds(thresholds.get("p50_minutes")), _as_seconds(thresholds.get("p95_minutes")))
    return any(
        limit is not None and (_as_seconds(row.get(key)) or 0) > limit
        for key, limit in zip(("p50_minutes", "p95_minutes"), limits)
    )


def _worst_breached_day(trend: dict, thresholds: dict) -> dict | None:
    """The `days[]` row that breached hardest, or None if no day did.

    Hardest is the largest excess over either limit, so a day that went over on
    p95 alone is still picked ahead of a quiet one. A row's own `breached` flag
    is what `trend.breached_days` is built from, sample minimum included.
    """
    days = [d for d in _rows(trend) if isinstance(d, dict) and d.get("breached")]
    if not days:
        return None
    # Through _as_seconds on both sides: the ratio is the same in either unit,
    # and it is the file's existing filter for a figure that is not a number.
    limits = (_as_seconds(thresholds.get("p50_minutes")), _as_seconds(thresholds.get("p95_minutes")))

    def excess(row: dict) -> float:
        return max(
            (_as_seconds(row.get(key)) or 0) / limit if limit else 0
            for key, limit in zip(("p50_minutes", "p95_minutes"), limits)
        )

    return max(days, key=excess)


def pool_note(artifact: dict | None, now: datetime, prev: dict | None) -> dict | None:
    """Rule 8: the note's numbers while the pool is backed up, else None.

    `artifact` is the pool-pressure periodic's pool-pressure.json, None when
    the job has published none. `prev` is the previous tick's note and carries
    the episode's `since`, as rule 7's does. The verdict is the periodic's and
    is not re-derived; staleness is the exception, because an artifact cannot
    report that it has stopped being written.
    """
    if not isinstance(artifact, dict):
        return None
    measured = parse_iso(artifact.get("window_end"))
    verdict = artifact.get("verdict")
    if measured is None or now - measured > POOL_STALE_AFTER:
        # Stale outranks the verdict it carries: the numbers may be hours old.
        verdict = POOL_STALE
    elif verdict not in (POOL_BREACH, POOL_UNMEASURED):
        return None
    # `since` opens on the first note and carries through the episode, but a
    # BREACH does not inherit one from a stretch that only ever said the queue
    # could not be read: "runs are waiting since Monday" over two days nobody
    # measured claims more than the readings do. `breach_seen` is what makes
    # the two directions differ -- a breach that goes STALE and comes back
    # keeps its real start, because that start was measured.
    before = prev or {}
    breach_seen = bool(before.get("breach_seen")) or verdict == POOL_BREACH
    carried = before.get("since") if verdict != POOL_BREACH or before.get("breach_seen") else None
    note = {
        "since": carried or iso(now),
        "verdict": verdict,
        "breach_seen": breach_seen,
        "measured_at": iso(measured) if measured else None,
    }
    if verdict == POOL_STALE:
        # No numbers at all. A reading from hours ago is not evidence about
        # now, and a field that is present will eventually be rendered as
        # though it were current.
        return note
    trend = _section(artifact, "trend")
    pool = _section(artifact, "pool")
    thresholds = _section(artifact, "thresholds")
    # The numbers that justify the verdict, not the window's. The periodic
    # breaches on a single day's row, on a run waiting past p95 right now, or
    # on a run refused a project in its recent window (pool_pressure.py's
    # `breached_days or live_breach or recent_failed`) and never on the
    # seven-day aggregate, which after one bad day sits back inside its own
    # limit -- printing it under "onboard a project" contradicts the alert.
    #
    # The recent stretch comes first when it has the runs to be judged and is
    # itself over a limit, because a verdict that lasts a week outlives the day
    # that earned it: a Thursday incident is otherwise evidenced by Monday. It
    # has to breach on its own to be quoted at all -- a stretch inside both
    # limits is the same contradiction, only newer. Below the sample floor, or
    # back inside them, the worst breached day is what is left to show.
    recent = _section(artifact, "recent")
    quotable = bool(recent.get("judged")) and _over_limit(recent, thresholds)
    day = {} if quotable else (_worst_breached_day(trend, thresholds) or {})
    source = recent if quotable else day
    longest = _longest_wait_s(_section(artifact, "queue"))
    # The waits count from the moment Deck was read, which a live run stamps
    # in the queue block; it falls after window_end, the sweep's bound.
    queue_read_at = parse_iso(_section(artifact, "queue").get("read_at")) or measured
    limit_p50 = _as_seconds(thresholds.get("p50_minutes"))
    backlog = None if longest is None or limit_p50 is None else longest > limit_p50
    return note | {
        "day": day.get("day"),
        "window_hours": recent.get("hours") if quotable else None,
        "p50_s": _as_seconds(source.get("p50_minutes")),
        "p95_s": _as_seconds(source.get("p95_minutes")),
        # The longest current wait, and whether it is a backlog. Judged once
        # here: the alert, the digest and the Brief all ask, and a verdict
        # lasting a week outlives the queue that earned it. Against the p50
        # limit, the periodic's own bar for a bad day -- `over_threshold`, the
        # subset already past p95, misses a pool full all afternoon at half an
        # hour a run. None when nothing can answer: Deck unread, or no limit.
        "waiting_longest_s": longest,
        "waiting_now": backlog,
        # When this backlog began, not when the episode did: the verdict spans
        # a week, so "waiting since Monday" can stand over a Thursday jam. The
        # oldest queued run dates it, and only while there is one.
        "waiting_since": iso(queue_read_at - timedelta(seconds=longest)) if backlog else None,
        "over_threshold": _section(artifact, "queue").get("over_threshold") or 0,
        "threshold_p50_s": limit_p50,
        "threshold_p95_s": _as_seconds(thresholds.get("p95_minutes")),
        "free": pool.get("free"),
        "total": pool.get("total"),
        # The periodic's third trigger and what it names: runs refused a
        # project in its recent window, and the projects leased under an owner
        # that names no build (a person's repair, or a job that forgot the
        # convention). None from an artifact written before the fields existed.
        "lease_failures": _count(recent.get("lease_failures")),
        "lease_failures_hours": _count(recent.get("hours")),
        "no_build_id": _held_count(artifact.get("no_build_id")),
        "cause": artifact.get("cause"),
        # The cap the newest run in the window ran under; the CONCURRENCY_CAP
        # message names it as the limit the presubmit ran at.
        "max_concurrency": artifact.get("max_concurrency"),
        # What that message says about the harm: the days the periodic
        # breached on, the longest wait among them (the window's when none
        # is a day's), and how many runs are queued right now.
        "breached_days": [d for d in _rows(trend, "breached_days") if isinstance(d, str)],
        "worst_s": _worst_breached_s(trend),
        "waiting": _count(_section(artifact, "queue").get("waiting")),
    }


def _worst_breached_s(trend: dict) -> int | None:
    """The longest wait among the days that breached, else the window's; each
    value through `_as_seconds`, as the neighbouring readers do, so a bad one
    neither wins nor blocks the fallback."""
    days = [d for d in _rows(trend) if isinstance(d, dict) and d.get("breached")]
    worst = [s for d in days if (s := _as_seconds(d.get("worst_minutes"))) is not None]
    return max(worst) if worst else _as_seconds(trend.get("worst_minutes"))


def _count(value) -> int | None:
    """A non-negative integer from the artifact, or None for anything else."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _held_count(held) -> int | None:
    """How many projects `no_build_id` (owner to count) adds up to."""
    if not isinstance(held, dict):
        return None
    counts = [_count(v) for v in held.values()]
    return None if any(c is None for c in counts) else sum(counts)


def pool_wait_p50_s(artifact: dict | None, now: datetime) -> int | None:
    """The digest's `typical wait`: the median of the artifact's newest day.

    `trend.p50_minutes` is the seven-day figure and belongs to the note; the
    digest headline says "last 24h", so it reads the newest judged `days[]`
    row. None when there is no artifact, it is too old, or every row inside the
    heading went unjudged -- a quiet weekend would otherwise print Friday's
    median as today's.
    """
    if not isinstance(artifact, dict):
        return None
    measured = parse_iso(artifact.get("window_end"))
    if measured is None or now - measured > POOL_STALE_AFTER:
        return None
    # An UNMEASURED artifact still carries the days that did read; the headline
    # must not quote one above the note that says the wait is unknown.
    if artifact.get("verdict") == POOL_UNMEASURED:
        return None
    # The newest judged row, not the newest row. The producer withholds a
    # verdict below its sample floor, and at 13:00 UTC today's row holds only
    # the overnight runs -- one slow run would otherwise be the morning's
    # typical wait. Withholding the figure instead costs the headline on every
    # quiet morning, and a night with no runs at all already falls back, since
    # the producer writes no row for an empty day. Rows are oldest first, so
    # the first one outside POOL_DIGEST_DAYS ends the walk.
    for row in reversed(_rows(_section(artifact, "trend"))):
        if not isinstance(row, dict):
            continue
        try:
            day = datetime.strptime(row["day"], POOL_DAY_FORMAT).date()
        except (KeyError, TypeError, ValueError):
            continue
        if (measured.date() - day).days >= POOL_DIGEST_DAYS:
            break
        if row.get("judged"):
            return _as_seconds(row.get("p50_minutes"))
    return None


def pool_evidence(pool: dict) -> str:
    if pool["verdict"] == POOL_STALE:
        return (
            f"queue wait unmeasured: last reading {pool['measured_at'] or 'never'};"
            " the hourly pool-pressure job has missed the last few"
        )
    if pool["verdict"] == POOL_UNMEASURED:
        return "pool pressure: the hourly check ran but could not read how long recent runs waited"
    # UNKNOWN *is* the pool read failing, so the counts are absent on exactly
    # the breach that most wants explaining. Say the wait and stop.
    counted = pool["free"] is not None and pool["total"] is not None
    projects = f"; {pool['free']} of {pool['total']} projects free" if counted else ""
    if counted and pool.get("no_build_id"):
        projects += f", {pool['no_build_id']} leased with no build ID in the owner"
    return f"backed-up pool: {pool_measurement(pool)}{projects}"


def pool_span(pool: dict) -> str | None:
    """Which stretch the note's numbers cover, or None when it carries none.

    `pool_note` sets `window_hours` when the periodic could judge the recent
    stretch and `day` when it fell back to the worst breached day, so the three
    readers that quote numbers do not each decide which it was. A label with no
    numbers under it is worse than no label: a breach carried by the live queue
    alone has neither, and would otherwise read "median wait ?".
    """
    if pool.get("p50_s") is None and pool.get("p95_s") is None:
        return None
    hours = pool.get("window_hours")
    if hours:
        return f"last {hours}h"
    return f"worst day {pool['day']}" if pool.get("day") else None


def pool_measurement(pool: dict) -> str:
    """Where the breach is, in the periodic's own terms: the stretch it
    measured, the live queue, or both. post_health and the page read the same
    fields."""
    parts = []
    span = pool_span(pool)
    if span:
        parts.append(
            f"{span} median {wait_text(pool['p50_s'])} against"
            f" {minutes_text(pool['threshold_p50_s'])} min,"
            f" p95 {wait_text(pool['p95_s'])} against"
            f" {minutes_text(pool['threshold_p95_s'])}"
        )
    if pool.get("over_threshold"):
        parts.append(
            f"{pool['over_threshold']} run{'' if pool['over_threshold'] == 1 else 's'}"
            f" waiting now past {minutes_text(pool['threshold_p95_s'])} min"
        )
    refused = pool.get("lease_failures")
    if refused:
        hours = pool.get("lease_failures_hours")
        stretch = f" in the last {hours}h" if hours else ""
        parts.append(f"{refused} run{'' if refused == 1 else 's'} refused a project{stretch}")
    # A BREACH always has one of the three; this is what a contract violation
    # reads as, rather than a sentence with a blank in it.
    return "; ".join(parts) or "the periodic reported a breach with no measured stretch and no live queue"


# --------------------------------------------------------------------------- #
# Advice
# --------------------------------------------------------------------------- #


def load_case_notes(path: pathlib.Path | None) -> dict[str, dict]:
    """case-notes.yaml's `notes` map, or {} when absent or unreadable."""
    if path is None or not path.is_file():
        return {}
    try:
        import yaml  # optional flavor, exactly as render.py treats it
    except ImportError:
        print(f"warning: pyyaml is not installed; {path} ignored, no tracking issues will be cited", file=sys.stderr)
        return {}
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError:
        return {}
    notes = raw.get("notes") if isinstance(raw, dict) else None
    return notes if isinstance(notes, dict) else {}


def tracking_issues(cases: list[str], notes: dict[str, dict]) -> list[str]:
    issues: list[str] = []
    for case in cases:
        entry = notes.get(case) or {}
        for issue in entry.get("issues") or []:
            if issue not in issues:
                issues.append(str(issue))
    return issues


def issue_tag(issue) -> str | None:
    """ghcli.issue_tag for the {number, url} the poster filed or adopted:
    "#N" for this repository's, the URL for the issues repository's; None
    otherwise. case-notes.yaml's issues stay the `#N` they are written as."""
    return ghcli.issue_tag(issue)


def issue_for(issue, condition: str | None) -> dict | None:
    """The poster's tracking issue when it belongs to this condition. The
    bot files one for an outage and one for a build-cluster event, and
    records which (`condition`); an outage's issue is not the lost pods'
    tracking nor the reverse. One with no `condition` predates the key, and
    only outages filed issues then, so it is an outage's."""
    if not issue_tag(issue):
        return None
    filed_for = issue.get("condition") or SHARED_BREAK
    return issue if filed_for == condition else None


def all_tracking(cases: list[str], notes: dict, issue) -> list[str]:
    """case-notes.yaml's issues for these cases, plus the bot's own if it is
    not already among them."""
    issues = tracking_issues(cases, notes)
    tag = issue_tag(issue)
    if tag and not ghcli.has_issue(issues, tag):
        issues.append(tag)
    return issues


def recovery_bar(condition: str | None) -> str:
    """What `recovered` counts on the way out of `condition`, in words."""
    return RECOVERY_BAR_VERDICT if condition == DEADLINE_KILL else RECOVERY_BAR_GREEN


def advice_for(
    state: str,
    condition: str | None,
    cases: list[str],
    storm_end: datetime | None,
    notes: dict,
    recovering: bool = False,
    issue: dict | None = None,
    incident: dict | None = None,
) -> str:
    """What the reader should do. Keyed on the condition, not on whether it
    is still firing: a storm being left is still a storm, not a setup
    failure. `incident` is the numbers behind the cause (assess), read for
    the lost-pod advice's nodes, time and count."""
    if state == GREEN:
        return ADVICE_GREEN
    if recovering and condition == DEADLINE_KILL:
        return ADVICE_RECOVERING_VERDICT.format(count=RECOVERY_GREEN_RUNS)
    if recovering:
        return ADVICE_RECOVERING.format(count=RECOVERY_GREEN_RUNS)
    if condition == SHARED_BREAK:
        issues = all_tracking(cases, notes, issue)
        return ADVICE_OUTAGE.format(tracking=", ".join(issues) if issues else ADVICE_OUTAGE_NO_ISSUE)
    if condition == DEADLINE_KILL:
        issues = all_tracking(cases, notes, issue)
        return ADVICE_DEADLINE_KILL.format(
            minutes=int(PROW_JOB_TIMEOUT.total_seconds() // 60),
            tracking=", ".join(issues) if issues else ADVICE_OUTAGE_NO_ISSUE,
        )
    if condition == STORM:
        when = hhmm(storm_end + STORM_COOLDOWN) if storm_end else "the storm ends"
        return ADVICE_STORM.format(when=when)
    if condition == DELEGATION_CEILING:
        return ADVICE_CEILING
    if condition == FORGE_OUTAGE:
        return ADVICE_FORGE
    if condition == LOST_PODS:
        incident = incident or {}
        return ADVICE_LOST_PODS.format(
            nodes=node_list(incident.get("nodes") or {}),
            when=reader_clock(parse_iso(incident.get("window_start"))),
            count=incident.get("runs", 0),
        )
    if condition == FIXTURE_DRIFT:
        incident = incident or {}
        roles = list(incident.get("roles") or [])
        remedy = fixture_no_reapply(incident)
        if remedy:
            return ADVICE_FIXTURE_NO_REAPPLY.format(
                roles=", ".join(roles) or "the drifted fixture roles",
                projects=_project_list(list(incident.get("projects") or [])) or "the drifted projects",
                remedy=remedy,
            )
        capacity = [role for role in roles if role in CAPACITY_ROLES]
        template = ADVICE_FIXTURE_CAPACITY if roles and len(capacity) == len(roles) else ADVICE_FIXTURE_DRIFT
        advice = template.format(
            roles=", ".join(roles) or "the drifted fixture roles",
            projects=_project_list(list(incident.get("projects") or [])) or "the drifted projects",
        )
        if capacity and len(capacity) < len(roles):
            advice += ADVICE_FIXTURE_CAPACITY_MIXED.format(roles=", ".join(capacity))
        return advice
    if condition == POOL_DRIFT:
        return _pool_drift_advice(incident or {})
    return ADVICE_SETUP


def fixture_no_reapply(incident: dict) -> str | None:
    """The remedy sentences, one per kind, when every drift line on a
    fixture-drift incident is one no re-apply clears; None otherwise. The age
    gate names the latest time any project's gate passes."""
    kinds: dict[str, set[str]] = {}
    clears_at = None
    for roles in (incident.get("drift") or {}).values():
        for role, lines in roles.items():
            if not fixture_state.reapply_clears_nothing(lines):
                return None
            for line in lines:
                kinds.setdefault(fixture_state.no_reapply_op(line), set()).add(role)
                when = fixture_state.age_gate_clears_at(line)
                if when and (clears_at is None or when > clears_at):
                    clears_at = when
    if not kinds:
        return None
    day = f"{clears_at.astimezone(READER_TZ):%a} " if clears_at else ""
    return " ".join(
        FIXTURE_NO_REAPPLY_REMEDY[op].format(roles=", ".join(sorted(roles)), when=day + reader_clock(clears_at))
        for op, roles in sorted(kinds.items())
    )


def pool_drift_split(incident: dict) -> tuple[list[str], list[str], list[str]]:
    """(findings a leased run reds on, findings it passes with, projects one
    of the former is on), as assess() carried them in the incident. An
    incident written before the split was carried (a held one from an
    earlier tick) has no classification, so every finding is one a run reds
    on and every project is named: the wording from before the split."""
    findings = list(incident.get("roles") or [])
    projects = list(incident.get("projects") or [])
    loud = list(incident["reds_runs"]) if "reds_runs" in incident else findings
    silent = list(incident.get("passes_leases") or [])
    loud_projects = list(incident["reds_runs_projects"]) if "reds_runs_projects" in incident else projects
    return loud, silent, loud_projects


def _pool_drift_advice(incident: dict) -> str:
    """ADVICE_POOL_DRIFT names the findings a leased run reds on and the
    projects they are on; a finding a leased run passes with gets the
    opposite advice, on its own or as a tail after the others."""
    loud, silent, loud_projects = pool_drift_split(incident)
    nightly = [finding for finding in silent if pool_state.reds_nightly_drift_case(finding)]
    nightly_tail = ADVICE_POOL_DRIFT_NIGHTLY_TAIL.format(findings=", ".join(nightly)) if nightly else ""
    if silent and not loud:
        return ADVICE_POOL_DRIFT_SILENT.format(
            findings=", ".join(silent),
            projects=_project_list(list(incident.get("projects") or [])) or "the drifted projects",
        ) + nightly_tail
    text = ADVICE_POOL_DRIFT.format(
        findings=", ".join(loud) or "the findings",
        projects=_project_list(loud_projects) or "the drifted projects",
    )
    if silent:
        text += ADVICE_POOL_DRIFT_SILENT_TAIL.format(findings=", ".join(silent))
    return text + nightly_tail


# --------------------------------------------------------------------------- #
# The state machine
# --------------------------------------------------------------------------- #


def assess(
    runs,
    now: datetime,
    roster: Roster,
    fixture_state_doc: dict | None = None,
    pool_state_doc: dict | None = None,
    pool_pressure: dict | None = None,
    previously_applying=(),
    vertex_429: dict | None = None,
    carried_applying=(),
) -> dict:
    """Apply rules 1-4 to the runs visible at `now`, rule 3c to the fleet
    scan and rule 3e to the pool scan when one was given; no hysteresis yet.
    `pool_pressure` is the periodic's artifact, read for the projects the
    reconcile holds (reconcile_held), unioned with `carried_applying`, the
    ones an earlier tick on this same scan saw held (a hold that ended
    between two hourly reads is not forgotten); `previously_applying` the ones it held
    around the previous scan, from the previous health.json; `vertex_429` is
    vertex_429.py's reading, rule 2's evidence."""
    visible = [run for run in runs if run.finished <= now]
    full_runs = [run for run in visible if run.full]
    r1 = shared_break(full_runs, now, roster)
    r2 = storm(full_runs, now, vertex_429)
    # While the storm's repetitions are firing (confirmed or not), a thin
    # record on one pull request is the storm's symptom: rule 4 says nothing
    # about a collapse the storm's reach covers (its first hit run's finish,
    # less the calls before it). A collapse that finished before that is
    # named as usual: it cannot be the storm's.
    if r2["reps_fire"]:
        reach = r2["start"] - STORM_429_LOOKBACK
        r1["pr_caused"] = [line for line, latest in zip(r1["pr_caused"], r1["pr_caused_latest"]) if latest < reach]
    r2b = delegation_ceiling(full_runs, now)
    r2c = forge_outage(full_runs, now)
    r3 = setup_deaths(visible, now)
    r3b = lost_pods(visible, now)
    scanned_at = parse_iso((fixture_state_doc or {}).get(fixture_state.KEY_SCANNED_AT)) if isinstance(fixture_state_doc, dict) else None
    r3c = fixture_drift(fixture_state_doc, now, sorted(set(reconcile_held(pool_pressure, scanned_at)) | set(carried_applying)), previously_applying)
    r3d = deadline_kills(visible, now)
    r3e = pool_drift(pool_state_doc, now)

    if r1["fires"]:
        state, condition = OUTAGE, SHARED_BREAK
        cause = CAUSE_SHARED_BREAK.format(cases=", ".join(r1["cases"]))
    elif r3d["fires"]:
        state, condition = OUTAGE, DEADLINE_KILL
        cause = _deadline_cause(r3d["killed"], r3d["prs"], r3d["start"], r3d["end"])
    elif r3b["fires"]:
        state, condition = DEGRADED, LOST_PODS
        cause = CAUSE_LOST_PODS.format(count=len(r3b["lost"]), prs=len(r3b["prs"]), start=hhmm(r3b["start"]), end=hhmm(r3b["end"]))
    elif r2["fires"]:
        state, condition = DEGRADED, STORM
        cause = CAUSE_STORM.format(start=hhmm(r2["start"]), end=hhmm(r2["end"])) + (
            f" (peak 429 share {r2['rate']['peak'] * 100:.0f} %)" if r2["rate"]["read"] else " (429 rate not read)"
        )
    elif r2b["fires"]:
        state, condition = DEGRADED, DELEGATION_CEILING
        cause = CAUSE_CEILING.format(reps=r2b["reps"], prs=len(r2b["prs"]), start=hhmm(r2b["start"]), end=hhmm(r2b["end"]))
    elif r2c["fires"]:
        state, condition = DEGRADED, FORGE_OUTAGE
        cause = CAUSE_FORGE.format(prs=len(r2c["prs"]), start=hhmm(r2c["start"]), end=hhmm(r2c["end"]))
    elif r3["fires"]:
        state, condition = DEGRADED, SETUP_DEATHS
        cause = CAUSE_SETUP.format(count=len(r3["deaths"]), prs=_pr_list(r3["prs"]))
    elif r3c["fires"]:
        state, condition = DEGRADED, FIXTURE_DRIFT
        cause = CAUSE_FIXTURE_DRIFT.format(roles=", ".join(r3c["roles"]), projects=len(r3c["projects"]))
    elif r3e["fires"]:
        # Below fixture drift: a drifted fixture takes the cases that read it
        # out of the gate (they red only on a run whose own lease-time scan
        # could not read the role), a drifted grant reds whatever the agent
        # asks of it; both are the
        # pool's and neither is a run-based signal. A finding a leased run
        # passes with (`passes_leases`) reds nothing, and the advice says so.
        state, condition = DEGRADED, POOL_DRIFT
        cause = CAUSE_POOL_DRIFT.format(findings=", ".join(r3e["roles"]), projects=len(r3e["projects"]))
    else:
        state, condition, cause = GREEN, None, ""

    evidence = r1["evidence"] + r3d["evidence"] + r3b["evidence"] + r2["evidence"] + r2b["evidence"] + r2c["evidence"] + r3["evidence"] + r3c["evidence"] + r3e["evidence"] + r1["pr_caused"]
    if r1["fires"] and r2["fires"]:
        # Both true at once on 2026-09-02: the break is the state, the
        # storm is context the reader still needs.
        evidence.append(CAUSE_STORM.format(start=hhmm(r2["start"]), end=hhmm(r2["end"])) + " overlaps the break")

    # Currency for rule 6's entry check: whether one of the newest full runs
    # carries the firing condition's signature. Setup deaths, lost pods and
    # deadline kills are counted, not signed; their count is their currency.
    recent = full_runs[-TRANSITION_MIN_RUNS:]
    if condition == SHARED_BREAK:
        signature = r1["signature_runs"]
    elif condition == STORM:
        signature = {run.build_id for run in full_runs if run.storm_reps > 0}
    elif condition == DELEGATION_CEILING:
        signature = {run.build_id for run in full_runs if run.ceiling_reps > 0}
    elif condition == FORGE_OUTAGE:
        signature = {run.build_id for run in full_runs if run.forge_reps > 0}
    else:
        signature = set()
    current = condition in COUNTED_CONDITIONS or any(run.build_id in signature for run in recent)
    # The numbers behind the cause, for the one-sentence message: which
    # pull requests the firing condition touched, how many runs, and the
    # storm's window -- or, for lost pods, the span of the losses, the
    # nodes with a count each, and whether it is a build-cluster event.
    if condition == SHARED_BREAK:
        incident = {"prs": r1["prs"], "runs": r1["runs"], "window_start": None, "window_end": None}
    elif condition == STORM:
        incident = {"prs": r2["prs"], "runs": r2["runs"], "window_start": iso(r2["start"]), "window_end": iso(r2["end"]), "causes": r2["causes"]}
    elif condition == DELEGATION_CEILING:
        # `reps` beside the storm's keys: the message says how many
        # repetitions ended at the wait, not only how many runs held one.
        incident = {"prs": r2b["prs"], "runs": r2b["runs"], "reps": r2b["reps"], "window_start": iso(r2b["start"]), "window_end": iso(r2b["end"])}
    elif condition == FORGE_OUTAGE:
        incident = {"prs": r2c["prs"], "runs": r2c["runs"], "window_start": iso(r2c["start"]), "window_end": iso(r2c["end"])}
    elif condition == SETUP_DEATHS:
        incident = {"prs": r3["prs"], "runs": len(r3["deaths"]), "window_start": None, "window_end": None}
    elif condition == DEADLINE_KILL:
        incident = {"prs": r3d["prs"], "runs": len(r3d["killed"]), "window_start": iso(r3d["start"]), "window_end": iso(r3d["end"])}
    elif condition == LOST_PODS:
        incident = {
            "prs": r3b["prs"],
            "runs": len(r3b["lost"]),
            "window_start": iso(r3b["start"]),
            "window_end": iso(r3b["end"]),
            "nodes": r3b["nodes"],
            "event": r3b["event"],
        }
    elif condition == FIXTURE_DRIFT:
        # No pull requests and no runs: the scan is the evidence. The
        # window opens at the scan that fired; the roles, the projects and
        # what was observed on each are what the message and the issue name.
        incident = {
            "prs": [],
            "runs": 0,
            "window_start": iso(r3c["scanned_at"]),
            "window_end": None,
            "roles": r3c["roles"],
            "projects": r3c["projects"],
            "drift": r3c["drift"],
            "reads": r3c["reads"],
        }
    elif condition == POOL_DRIFT:
        # The same shape as fixture drift, with the verifier's finding ids
        # as `roles`, the repair command per project and finding beside what
        # was observed, and the checks the exit has to see read again.
        incident = {
            "prs": [],
            "runs": 0,
            "window_start": iso(r3e["scanned_at"]),
            "window_end": None,
            "roles": r3e["roles"],
            "projects": r3e["projects"],
            "drift": r3e["drift"],
            "repairs": r3e["repairs"],
            "reads": r3e["reads"],
            # The firing findings a leased run passes with, the ones it reds
            # on, and the firing projects one of the latter is on: the
            # advice, the Chat sentence and the issue body word the
            # consequence from these three and classify nothing themselves.
            "passes_leases": [unit for unit in r3e["roles"] if unit in r3e["passes_leases"]],
            "reds_runs": [unit for unit in r3e["roles"] if unit not in r3e["passes_leases"]],
            "reds_runs_projects": [
                project for project in r3e["projects"] if any(unit not in r3e["passes_leases"] for unit in r3e["drift"].get(project) or {})
            ],
        }
    else:
        incident = None
    last_lost_pod = max((run.finished for run in visible if run.lost_pod), default=None)
    last_deadline_kill = max((run.finished for run in visible if run.deadline_kill), default=None)
    # Lost pods and deadline kills fire on a two-hour window; the gate leaves
    # them only once RECOVERY_GREEN_RUNS runs have landed after the last loss
    # or kill (recovered), and the list below holds them to the same bar, or
    # a quiet night would read as the nodes healed.
    awaiting_runs = {
        LOST_PODS: last_lost_pod is not None and not _runs_landed_after(full_runs, last_lost_pod, verdict_only=False),
        DEADLINE_KILL: last_deadline_kill is not None and not _runs_landed_after(full_runs, last_deadline_kill, verdict_only=True),
    }
    return {
        "state": state,
        "condition": condition,
        "cause": cause,
        "failing_cases": r1["cases"] if r1["fires"] else [],
        "evidence": evidence,
        "storm_end": r2["end"] if r2["fires"] else None,
        "incident": incident,
        "current": current,
        "full_runs": full_runs,
        "last_setup_death": max((run.finished for run in visible if run.setup_death), default=None),
        "last_lost_pod": last_lost_pod,
        "last_deadline_kill": last_deadline_kill,
        "roster": roster,
        "fixture": r3c,
        "pool_state": r3e,
        "vertex_429": r2["rate"],
        # Every condition whose rule still fires, whose scan could not say, or
        # whose run-based exit is not yet met, whatever condition won above:
        # the poster closes a bot-filed tracking issue when its condition
        # leaves this list (#3664).
        "open_conditions": [
            name
            for name, rule in ((SHARED_BREAK, r1), (DEADLINE_KILL, r3d), (LOST_PODS, r3b), (STORM, r2), (DELEGATION_CEILING, r2b), (FORGE_OUTAGE, r2c), (SETUP_DEATHS, r3), (FIXTURE_DRIFT, r3c), (POOL_DRIFT, r3e))
            if _unresolved(rule) or awaiting_runs.get(name, False)
        ],
    }


def _runs_landed_after(full_runs, after: datetime, verdict_only: bool) -> bool:
    """recovered()'s run bar for a loss or a kill: the newest
    RECOVERY_GREEN_RUNS full runs -- green ones for lost pods, ones with a
    verdict either way for deadline kills -- all finished after `after`, on
    distinct pull requests."""
    pool = [run for run in full_runs if run.has_verdict] if verdict_only else full_runs
    recent = pool[-RECOVERY_GREEN_RUNS:]
    if len(recent) < RECOVERY_GREEN_RUNS or any(run.finished <= after for run in recent):
        return False
    if not verdict_only and any(run.result != RUN_SUCCESS for run in recent):
        return False
    return len(_prs(recent)) >= RECOVERY_GREEN_RUNS


def _unresolved(rule: dict) -> bool:
    """A rule that fires, or a scan rule with no full reading to clear on: no
    document, a stale one, one that could check no project or skipped some
    (the incident's may be among them, as _scan_hold's `waiting` guards),
    or a hand run over a few named projects."""
    if rule["fires"] or rule.get("known") is False:
        return True
    if rule.get("known") and rule.get("checked", 0) < rule.get("total", 0):
        return True
    return any(bool(rule.get(key)) for key in ("stale", "unknown", "partial"))


def recovered(full_runs, prev: dict, since: datetime, last_setup_death: datetime | None, roster: Roster, last_lost_pod: datetime | None = None, last_deadline_kill: datetime | None = None) -> bool:
    """Rule 6's exit: the last RECOVERY_GREEN_RUNS full runs are green, on
    distinct pull requests, all finished after the incident began, and none
    carries the signature of the condition being left -- a collapse of one
    of its cases for a shared break, STORM_RUN_SIGNATURE_REPS storm
    repetitions for a storm, CEILING_RUN_SIGNATURE_REPS ceiling repetitions
    for a delegation-ceiling wave, a setup death after it for setup deaths,
    a lost pod after it for lost pods. A deadline-kill outage is the one
    exception: the same count of runs with a verdict, green or red, after the
    last kill. Judged from the runs themselves rather than
    from the rule's window, so the runs that constituted the incident never
    count as its recovery once the window has rolled past them."""
    if prev.get("condition") == DEADLINE_KILL:
        # A verdict either way is the proof: the gate is grading again. Green
        # alone would hold the outage through a stretch of honest reds.
        recent = [run for run in full_runs if run.has_verdict][-RECOVERY_GREEN_RUNS:]
        if len(recent) < RECOVERY_GREEN_RUNS:
            return False
        if any(run.finished <= since or (last_deadline_kill is not None and run.finished <= last_deadline_kill) for run in recent):
            return False
        return len(_prs(recent)) >= RECOVERY_GREEN_RUNS
    recent = full_runs[-RECOVERY_GREEN_RUNS:]
    if len(recent) < RECOVERY_GREEN_RUNS:
        return False
    if any(run.result != RUN_SUCCESS or run.finished <= since for run in recent):
        return False
    if len(_prs(recent)) < RECOVERY_GREEN_RUNS:
        return False
    condition = prev.get("condition")
    # The cases the incident named, but only while they are still admitted:
    # demoting the broken case is the documented fix for a rung-4 shared
    # break (hack/ci-eval-pr.sh), and once it is a hold-out its collapses
    # red nobody, so they cannot hold the gate in OUTAGE either.
    cases = set(prev.get("failing_cases") or [])
    carries = {
        SHARED_BREAK: lambda run: bool(run.collapsed_cases() & cases & roster.at(run.started or run.finished)),
        STORM: lambda run: run.storm_reps >= STORM_RUN_SIGNATURE_REPS,
        DELEGATION_CEILING: lambda run: run.ceiling_reps >= CEILING_RUN_SIGNATURE_REPS,
        FORGE_OUTAGE: lambda run: run.forge_reps >= FORGE_RUN_SIGNATURE_REPS,
        SETUP_DEATHS: lambda run: last_setup_death is not None and run.finished <= last_setup_death,
        LOST_PODS: lambda run: last_lost_pod is not None and run.finished <= last_lost_pod,
    }.get(condition, lambda run: False)
    return not any(carries(run) for run in recent)


def _failed_checks(shown) -> set[str]:
    """The checks a project's current `<check>/failed` findings name."""
    return {unit[: -len(SCAN_FAILED_SUFFIX)] for unit in shown if unit.endswith(SCAN_FAILED_SUFFIX)}


def _units_still_shown(units: set[str], shown, failing) -> bool:
    """Whether any of an incident's units is still in a project's current
    findings. The verifier's synthesised `<check>/failed` names a check that
    failed with nothing more specific to say; it stands for the check, so it
    is still shown while that check is still failing (`failing`: the
    project's drifted checks), whatever its findings are now named -- a named
    finding joining it must not read as its recovery."""
    if units & set(shown):
        return True
    failing = set(failing)
    return any(unit.endswith(SCAN_FAILED_SUFFIX) and unit[: -len(SCAN_FAILED_SUFFIX)] in failing for unit in units)


def _scan_hold(scan_result: dict, incident: dict | None, label: str) -> str | None:
    """Rule 6's exit for a scan condition: why this tick's scan cannot end
    the incident, or None when it can. Entering took a scan that saw the
    drift; leaving takes a scan that could see the same units on the same
    projects and no longer shows it. A scan that is missing, stale, blind, or
    that recorded one of the incident's projects as not checked (its runner
    timed out, the grant went away) shows nothing about the item, so the
    incident holds rather than posting a recovery nothing observed.

    What has to be read again is the incident's `reads` per project -- the
    roles themselves for the fleet, the findings' checks for the pool; an
    incident recorded before `reads` existed falls back to its roles."""
    if not scan_result.get("known"):
        return f"no {label} scan was read this tick"
    if scan_result.get("stale"):
        return f"the {label} scan is stale"
    if scan_result.get("unknown"):
        return f"the {label} scan could check no project"
    incident = incident or {}
    roles = set(incident.get("roles") or [])
    reads = incident.get("reads") if isinstance(incident.get("reads"), dict) else None
    read = scan_result.get("read") or {}
    # A project the pool's document no longer lists has left the mapping; it
    # is not waited on, or an incident on a retired project would hold
    # forever (one whose every project was retired ends here). A document a
    # hand run wrote for named projects is different: a project absent from
    # it was not read, and holds as unread below.
    scanned = set(scan_result.get("scanned") or [])
    named = list(incident.get("projects") or [])
    waiting = named if scan_result.get("partial") else [project for project in named if not scanned or project in scanned]
    current = scan_result.get("current") or {}

    def required(project):
        return set(reads.get(project, roles) if reads is not None else roles)

    # A check that failed with nothing named (`<check>/failed`) did not read
    # what the incident needs read again -- a policy that would not parse, a
    # listing that failed outside the unread grammar -- so it is not proof the
    # named finding is gone.
    unread = sorted(
        project
        for project in waiting
        if not required(project) <= set(read.get(project, [])) or required(project) & _failed_checks(current.get(project) or [])
    )
    if unread:
        return f"the {label} scan could not read {_project_list(unread)}"
    # Readable is not clean: the repeat rule that re-fires a persisting drift
    # reads the previous document, so an unread scan or a lost prior in
    # between lets the same drift arrive as "new" and not fire. The exit asks
    # the scan itself.
    failing = scan_result.get("failing") or {}
    still = sorted(project for project in waiting if _units_still_shown(roles, current.get(project) or [], failing.get(project) or []))
    if still:
        return f"the {label} scan still shows the drift on {_project_list(still)}"
    return None


def fixture_drift_hold(fixture: dict, incident: dict | None) -> str | None:
    """Rule 6's exit for fixture_drift (see _scan_hold)."""
    return _scan_hold(fixture, incident, FIXTURE_STATE_LABEL)


def pool_drift_hold(pool: dict, incident: dict | None) -> str | None:
    """Rule 6's exit for pool_drift (see _scan_hold)."""
    return _scan_hold(pool, incident, POOL_STATE_LABEL)


def scan_hold_for(condition: str, assessed: dict, incident: dict | None) -> str | None:
    """The hold reason for whichever scan condition is being left."""
    if condition == POOL_DRIFT:
        return pool_drift_hold(assessed["pool_state"], incident)
    return fixture_drift_hold(assessed["fixture"], incident)


def transition(prev: dict | None, assessed: dict, now: datetime) -> dict:
    """Rule 6: reconcile the raw assessment with the previous state.

    Returns {state, condition, cause, failing_cases, since, recovering}.
    """
    raw_state = assessed["state"]
    if not prev or prev.get("state") not in SEVERITY:
        # First tick ever: take the assessment, with the same currency bar
        # a transition up would need.
        if raw_state != GREEN and not assessed["current"]:
            return _keep(GREEN, None, "", [], now, recovering=False)
        return _keep(raw_state, assessed["condition"], assessed["cause"], assessed["failing_cases"], now, recovering=False)

    prev_state = prev["state"]
    since = parse_iso(prev.get("since")) or now
    up = SEVERITY[raw_state] > SEVERITY[prev_state]
    down = SEVERITY[raw_state] < SEVERITY[prev_state]

    if up:
        if assessed["current"]:
            return _keep(raw_state, assessed["condition"], assessed["cause"], assessed["failing_cases"], now, recovering=False)
        return _keep(prev_state, prev.get("condition"), prev.get("cause") or "", prev.get("failing_cases") or [], since, recovering=bool(prev.get("recovering")))

    if not down:
        # Same severity. The cause follows the evidence (a second case
        # joining a break changes what the reader should be told), but a
        # condition that has stopped firing does not reset `since`.
        # One exception: a scan condition that is being held (its scan is
        # stale, blind, or still shows the drift) is not replaced by a scan
        # condition that ranks at or below it -- the lower-ranked scan's, or
        # its own firing on other units -- unless the newcomer's incident
        # covers the held one (the drift spread: every held project is still
        # in `reads`, so the exit still needs them read clean). Replacing it
        # otherwise would let the state leave through a scan exit that never
        # read this incident's projects; the newcomer takes over once this
        # hold lifts. A higher-ranked scan condition (fixture drift over pool
        # drift, as assess() ranks them) and a run-based condition (a break,
        # lost pods, a storm) still displace it, as on every tick before.
        prev_condition = prev.get("condition")
        newcomer = assessed["condition"]
        if (
            prev_condition in SCAN_CONDITIONS
            and newcomer in SCAN_CONDITIONS
            and SCAN_CONDITIONS.index(newcomer) >= SCAN_CONDITIONS.index(prev_condition)
            and not (newcomer == prev_condition and _covers(assessed.get("incident"), prev.get("incident")))
            and scan_hold_for(prev_condition, assessed, prev.get("incident")) is not None
        ):
            kept = _keep(prev_state, prev_condition, prev.get("cause") or "", [], since, recovering=False)
            # The assessment's condition may be this very one on other
            # units; `held` is what tells adjudicate to keep the incident too.
            kept["held"] = True
            return kept
        return _keep(raw_state, assessed["condition"], assessed["cause"], assessed["failing_cases"], since, recovering=False)

    # Down. Leaving OUTAGE for a lesser live condition is immediate: the
    # break cleared and the storm is what is left. Leaving for GREEN waits
    # for the recovery bar.
    if raw_state != GREEN:
        return _keep(raw_state, assessed["condition"], assessed["cause"], assessed["failing_cases"], now, recovering=False)
    prev_condition = prev.get("condition")
    if prev_condition in SCAN_CONDITIONS:
        # The scan is the evidence both ways: the hourly scan that could read
        # the incident's roles on its projects and no longer shows the
        # repeated or widespread drift is the recovery (three green runs
        # could all have leased healthy projects and say nothing about the
        # fixture or the grant), and a scan that could not see them is not.
        if scan_hold_for(prev_condition, assessed, prev.get("incident")) is None:
            return _keep(GREEN, None, "", [], now, recovering=False)
        return _keep(prev_state, prev_condition, prev.get("cause") or "", [], since, recovering=False)
    if recovered(assessed["full_runs"], prev, since, assessed["last_setup_death"], assessed["roster"], assessed["last_lost_pod"], assessed.get("last_deadline_kill")):
        return _keep(GREEN, None, "", [], now, recovering=False)
    return _keep(prev_state, prev_condition, prev.get("cause") or "", prev.get("failing_cases") or [], since, recovering=True)


def _covers(new_incident, old_incident) -> bool:
    """Whether a scan incident includes every project and unit of another:
    the drift spread rather than moved, so taking the new one loses no read
    the old one's exit needed."""
    if not isinstance(new_incident, dict) or not isinstance(old_incident, dict):
        return False
    return set(old_incident.get("projects") or []) <= set(new_incident.get("projects") or []) and set(
        old_incident.get("roles") or []
    ) <= set(new_incident.get("roles") or [])


def _keep(state, condition, cause, cases, since, recovering):
    return {
        "state": state,
        "condition": condition,
        "cause": cause,
        "failing_cases": list(cases),
        "since": since,
        "recovering": recovering,
    }


def adjudicate(
    data: dict,
    now: datetime,
    prev: dict | None,
    roster: Roster,
    fixtures: dict | None = None,
    notes: dict | None = None,
    runs: list | None = None,
    wall_clock: datetime | None = None,
    posted: dict | None = None,
    pool_pressure: dict | None = None,
    fixture_state_doc: dict | None = None,
    pool_state_doc: dict | None = None,
    periodics_readings: dict | None = None,
    vertex_429: dict | None = None,
) -> dict:
    """data.json + previous health.json -> health.json (as a dict).

    `now` is the data's horizon, the instant every window is measured from.
    `wall_clock`, when given, is compared against it for staleness; a replay
    or a pinned `--now` passes None and is never stale. `posted` is the
    poster's state file (post_health.py), read for the tracking issue the
    bot filed: it rides in `issue` and the advice while the state is not
    GREEN and the condition is the one it was filed for (issue_for), and is
    dropped on recovery; it also holds the pool episode's start across a tick
    that read no artifact. `pool_pressure` is the pool-pressure periodic's
    artifact (rule 8); absent, the note and the digest's wait are None.
    `fixture_state_doc` is the hourly fleet scan's fixture-state.json when one
    is published; rule 3c reads it and the `fixture_state` block below
    summarises it for the poster. `pool_state_doc` is the pool scan's
    pool-state.json the same way, for rule 3e and the `pool_state` block.
    summarises it for the poster. `periodics_readings` is what
    periodics.py fetched of the watched Prow periodics' latest finished
    builds, by job; a failed or overdue one is a note beside the state
    (`periodics`), never a state, and `periodics_read` names the jobs a
    reading arrived for, so the poster can tell a job that recovered from
    one it lost sight of.
    """
    if runs is None:
        runs = load_runs(data)
    # The reconcile's holds, keyed by scan, from the last tick's memory
    # (FIXTURE_HOLDS_KEY, carried across ticks that read no scan). A tick
    # that already read this scan carries its `applying` forward (a hold seen
    # by an earlier tick on this scan still covers it) and its
    # `applying_previous` is the previous scan's; a tick that read the scan
    # this document calls `previous` gives its `applying` as the previous
    # scan's; a tick that read any other scan (an hour of lost ticks) says
    # nothing about either.
    prev_fleet = (prev or {}).get(FIXTURE_HOLDS_KEY) or {}
    prev_scan = parse_iso(prev_fleet.get("scanned_at"))
    this_scan = parse_iso(fixture_state_doc.get(fixture_state.KEY_SCANNED_AT)) if isinstance(fixture_state_doc, dict) else None
    last_scan = parse_iso((fixture_state_doc.get(fixture_state.KEY_PREVIOUS) or {}).get(fixture_state.KEY_SCANNED_AT)) if isinstance(fixture_state_doc, dict) and isinstance(fixture_state_doc.get(fixture_state.KEY_PREVIOUS), dict) else None
    previously_applying, carried_applying = [], []
    if prev_scan is not None and prev_scan == this_scan:
        previously_applying, carried_applying = prev_fleet.get("applying_previous") or [], prev_fleet.get("applying") or []
    elif prev_scan is not None and prev_scan == last_scan:
        previously_applying = prev_fleet.get("applying") or []
    assessed = assess(runs, now, roster, fixture_state_doc, pool_state_doc, pool_pressure, previously_applying, vertex_429, carried_applying)
    decided = transition(prev, assessed, now)
    issue = None
    if decided["state"] != GREEN:
        # The poster keeps the current condition's issue in `issue` and
        # every issue of the episode in `issues`; the one for the decided
        # condition is cited, wherever it sits.
        # The previous health.json stands in only while no poster state
        # carries `issues`: once one does it is the authority, and an issue
        # it dropped (closed by a human) must not come back through here.
        candidates = [(posted or {}).get("issue"), *((posted or {}).get("issues") or [])]
        if not isinstance(posted, dict) or "issues" not in posted:
            candidates.append((prev or {}).get("issue"))
        issue = next((match for match in (issue_for(candidate, decided["condition"]) for candidate in candidates) if match), None)
    evidence = list(assessed["evidence"])
    if decided["recovering"]:
        evidence.append(
            f"condition cleared; waiting for {RECOVERY_GREEN_RUNS} consecutive {recovery_bar(decided['condition'])}"
            " on distinct PRs before reporting GREEN"
        )
    elif decided["state"] != assessed["state"] and SEVERITY[assessed["state"]] > SEVERITY[decided["state"]]:
        evidence.append(f"{assessed['state']} condition seen but not yet current; holding {decided['state']}")
    elif decided.get("held") or (decided["condition"] == FIXTURE_DRIFT and not assessed["fixture"]["fires"]) or (decided["condition"] == POOL_DRIFT and not assessed["pool_state"]["fires"]):
        label = "fixture drift" if decided["condition"] == FIXTURE_DRIFT else "pool drift"
        evidence.append(f"{label} held: {scan_hold_for(decided['condition'], assessed, (prev or {}).get('incident'))}; a scan that reads those projects clean ends it")

    # A held state (recovering, a worse condition not yet current, or a scan
    # condition held against a scan newcomer, its own on other units
    # included) keeps the previous tick's numbers: the assessment's incident
    # describes the raw state and condition, not the ones being reported.
    kept_assessment = decided["state"] == assessed["state"] and decided["condition"] == assessed["condition"] and not decided.get("held")
    incident = assessed["incident"] if kept_assessment else (prev or {}).get("incident")
    if decided["condition"] == DEADLINE_KILL and decided["state"] != GREEN and isinstance(incident, dict):
        # The rule's window slides, so `window_start` is the oldest kill still
        # inside it; the outage's first kill is kept across ticks for the
        # surfaces that date the whole episode (the comment, the issue).
        previous = (prev or {}).get("incident") if (prev or {}).get("condition") == DEADLINE_KILL and (prev or {}).get("state") != GREEN else None
        starts = [s for s in ((previous or {}).get("first_kill"), (previous or {}).get("window_start"), incident.get("window_start")) if s]
        incident = dict(incident, first_kill=min(starts) if starts else None)
    advice = advice_for(
        decided["state"], decided["condition"], decided["failing_cases"], assessed["storm_end"], notes or {}, decided["recovering"], issue, incident
    )
    # Rule 7 rides beside the state, and only a GREEN one: inside a storm
    # or an outage the long runs are the incident's symptom (429 retries
    # stretch a run), and a note saying "not a break, /retest won't help"
    # beside advice to retest after the storm would contradict it. The
    # previous note is the only memory it needs; a health.json from before
    # the field, or from a non-GREEN tick, has none, so an episode that
    # outlasts an incident starts afresh when GREEN returns.
    slow = slow_gate(assessed["full_runs"], now, (prev or {}).get("slow") or None) if decided["state"] == GREEN else None
    if slow:
        evidence.append(slow_evidence(slow))
    non_green_end = (
        now
        if prev and prev.get("state") != GREEN
        else ((prev.get("since") if isinstance(prev.get("since"), datetime) else parse_iso((prev or {}).get("since"))) if prev and prev.get("state") == GREEN else None)
    )
    near_deadline_note = (
        near_deadline(
            assessed["full_runs"],
            now,
            (prev or {}).get("near_deadline") or None,
            non_green_end=non_green_end,
        )
        if decided["state"] == GREEN
        else None
    )
    if near_deadline_note:
        evidence.append(near_deadline_evidence(near_deadline_note))
    # Rule 8 rides beside the state in every state, unlike rule 7: the wait is
    # a different job's measurement of different data, so it cannot be this
    # incident's own symptom, and when leases are the incident it is the
    # explanation.
    # Aged against the wall clock: `now` is data.json's horizon, and one Prow
    # stall freezes it and the artifact together, so the switch never fires.
    pool_clock = wall_clock or now
    # A tick that read no artifact writes no note, so the next one has no
    # `prev` note to take the episode start from. health.json carries it
    # across those ticks itself: it is written every tick, muted or not,
    # where the poster's state file freezes on a mute or a crash and would
    # hand a later episode an older episode's start.
    prior = ((prev or {}).get("pool") or {})
    before_metrics = (prev or {}).get("metrics") or {}
    held = prior.get("since") or before_metrics.get("pool_since")
    # Whether the open episode has ever measured a breach, carried the same way
    # and for the same reason as its start: pool_note refuses to date a breach
    # from a monitoring-only stretch, and a blind tick must not answer that
    # question by forgetting.
    seen = prior.get("breach_seen") if prior else before_metrics.get("pool_breach_seen")
    pool = pool_note(pool_pressure, pool_clock, {"since": held, "breach_seen": bool(seen)})
    if pool:
        evidence.append(pool_evidence(pool))
    readings = periodics_readings if isinstance(periodics_readings, dict) else {}
    # An open note's start survives a blind tick through `periodics_since`,
    # as the pool episode's does through `pool_since`: a tick with readings
    # and no note for a job ends its episode; one with no readings keeps it.
    # `periodics_since` carries every open note's start, noted or blind, so it
    # is the one source the notes start from; jobs no longer watched drop out.
    before_since = {
        job: since
        for job, since in ((prev or {}).get("periodics_since") or {}).items()
        if isinstance(since, str) and job in periodics.WATCHED_BY_JOB
    }
    prev_notes = {job: {"since": since} for job, since in before_since.items()}
    # The wall clock, as the pool note's: a job that stopped is measured
    # against the time it is, not data.json's horizon, which a stalled
    # archive freezes together with the jobs.
    # Per job, consecutive failed checks (and per project, for the message),
    # so the hourly sweep's single flap is not news and two in a row are. The
    # counts live in the previous health.json; a tick that could not fetch it
    # starts them over, which would hide a told, still-failing job for a tick
    # or two, so on that tick the thresholds are off: a failed build is a note,
    # and the poster, which keys on the verdict, does not re-announce one it
    # has told.
    streaks = periodics.streaks(readings, (prev or {}).get("periodics_streaks"))
    superseded = periodics.superseded_jobs(readings, (prev or {}).get("periodics_superseded"))
    watched = periodics.assess(readings, pool_clock, prev_notes, streaks=streaks if prev is not None else None, superseded=superseded)
    evidence.extend(periodics.evidence(note) for _, note in sorted(watched.items()))
    # Per job: a job read this tick keeps its start only while it is noted;
    # a job with no reading this tick keeps whatever start it had.
    periodics_since = {job: since for job, since in before_since.items() if job not in readings}
    periodics_since.update({job: note["since"] for job, note in watched.items()})
    stale_after = DEFAULT_STALE_AFTER
    if isinstance(data.get("stale_after_s"), (int, float)):
        stale_after = timedelta(seconds=data["stale_after_s"])
    age = wall_clock - now if wall_clock is not None else None
    stale = age is not None and age > stale_after
    if stale:
        note = ADVICE_STALE.format(generated_at=iso(now), age=f"{int(age.total_seconds() // 3600)}h")
        evidence.append(note)
        advice = f"{note} {advice}".strip()
    out = {
        "schema_version": HEALTH_SCHEMA_VERSION,
        "state": decided["state"],
        "condition": decided["condition"],
        "since": iso(decided["since"]),
        "cause": decided["cause"],
        "failing_cases": decided["failing_cases"],
        "tracking_issues": all_tracking(decided["failing_cases"], notes or {}, issue),
        "issue": issue,
        "incident": incident,
        "evidence": evidence,
        "advice": advice,
        "recovering": decided["recovering"],
        "open_conditions": assessed["open_conditions"],
        # Rule 2's evidence: how much of the pool the Vertex 429 reading
        # covered, and its peak hourly share over the storm's hours when it
        # can judge, else why not.
        VERTEX_429_KEY: {
            "read": assessed["vertex_429"]["read"],
            "read_at": assessed["vertex_429"]["read_at"],
            "projects_read": assessed["vertex_429"]["projects_read"],
            "projects_failed": assessed["vertex_429"]["projects_failed"],
            "peak": assessed["vertex_429"]["peak"],
            "requests": assessed["vertex_429"]["requests"],
            "hour_end": iso(assessed["vertex_429"]["hour_end"]),
            "reason": assessed["vertex_429"]["reason"],
        },
        "stale": stale,
        "fixture_state": fixture_state_block(assessed["fixture"]),
        # The holds' memory: this scan's when one was read, else the last
        # tick's, so a blind tick forgets nothing.
        FIXTURE_HOLDS_KEY: (
            {"scanned_at": iso(assessed["fixture"]["scanned_at"]), "applying": list(assessed["fixture"].get("applying") or []), "applying_previous": list(assessed["fixture"].get("applying_previous") or [])}
            if assessed["fixture"].get("known") and "applying" in assessed["fixture"]
            else (prev_fleet or None)
        ),
        "pool_state": scan_block(assessed["pool_state"]),
        "slow": slow,
        "near_deadline": near_deadline_note,
        "pool": pool,
        "periodics": watched,
        "periodics_read": sorted(readings),
        "periodics_runs": periodics.runs(readings),
        "periodics_superseded": superseded,
        "periodics_streaks": streaks,
        "periodics_since": periodics_since,
        "metrics": metrics([run for run in runs if run.finished <= now], now, fixtures, roster),
        "dashboard_url": DASHBOARD_URL,
        # Where the bots file their issues (ghcli.DEFAULT_REPO): informational,
        # the pages read nothing from it; a reference above is "#N" for this
        # repository's issue and a full URL for the issues repository's.
        "issues_repo": ghcli.DEFAULT_REPO,
        "generated_at": iso(now),
    }
    # Beside the digest's other 24h numbers, but not derived from the runs
    # `metrics` reads -- the wait comes from the periodic, not from data.json.
    out["metrics"]["queue_wait_p50_s"] = pool_wait_p50_s(pool_pressure, pool_clock)
    # Whether the artifact was there at all, which no other field answers: the
    # note is None both for a healthy pool and for a fetch that failed, and
    # queue_wait_p50_s is None on a quiet day too. The poster needs the
    # difference -- going blind must not read as the episode ending.
    out["metrics"]["queue_wait_read"] = isinstance(pool_pressure, dict)
    # The open episode's start, kept only across blind ticks: a tick that read
    # the artifact and wrote no note ended the episode, so the next breach is
    # a new one and starts from its own clock.
    out["metrics"]["pool_since"] = pool["since"] if pool else (None if out["metrics"]["queue_wait_read"] else held)
    out["metrics"]["pool_breach_seen"] = pool["breach_seen"] if pool else (False if out["metrics"]["queue_wait_read"] else bool(seen))
    if age is not None:
        out["metrics"]["data_age_s"] = int(age.total_seconds())
    return out


def scan_block(scan_result: dict) -> dict | None:
    """health.json's `fixture_state` / `pool_state`: the scan's time, how
    many projects it could read, every project's drifted units this scan
    (roles or finding ids), and whether the scan was stale or saw nothing
    (`unknown`, with the commonest reason). None when no document was given."""
    if not scan_result.get("known"):
        return None
    return {
        "scanned_at": iso(scan_result["scanned_at"]),
        "projects": scan_result["total"],
        "checked": scan_result["checked"],
        "unread_units": scan_result.get("unread_units", 0),
        "absent_units": scan_result.get("absent_units", 0),
        "absent_projects": scan_result.get("absent_projects", 0),
        "drifted": scan_result["current"],
        "passes_leases": scan_result.get("passes_leases", []),
        "reds_runs": scan_result.get("reds_runs", []),
        "reds_runs_projects": scan_result.get("reds_runs_projects", []),
        "unknown": scan_result["unknown"],
        "stale": scan_result["stale"],
        "partial": bool(scan_result.get("partial")),
        "applying": list(scan_result.get("applying") or []),
        "applying_previous": list(scan_result.get("applying_previous") or []),
        "reason": scan_result["reason"],
    }


fixture_state_block = scan_block


# --------------------------------------------------------------------------- #
# Replay
# --------------------------------------------------------------------------- #


def replay(data: dict, step: timedelta, roster: Roster, start: datetime | None = None, end: datetime | None = None, notes: dict | None = None):
    """Yield (now, health) for every tick as if the job had run on schedule.

    Ticks are aligned to the step from the first run's finish (or `start`),
    up to the last run's finish (or `end`), inclusive of the first tick at
    or after `end`.
    """
    runs = load_runs(data)
    if not runs:
        return
    first = start or runs[0].finished
    last = end or runs[-1].finished
    now = first
    prev = None
    while True:
        health = adjudicate(data, now, prev, roster, notes=notes, runs=runs)
        yield now, health
        prev = health
        if now >= last:
            break
        now += step


def timeline(ticks, every: bool = False) -> list[dict]:
    """The state changes in a replay: [{at, state, cause, failing_cases, slow}].

    A change is a new state, a new condition, or a new set of failing
    cases within an OUTAGE -- the things the poster reacts to -- and the
    slow note (rule 7) appearing or clearing, since the poster reacts to
    that too. A storm window's bounds move every tick and are detail, not
    a change. `every` keeps all ticks.
    """
    out = []
    last = None
    for now, health in ticks:
        slow = health.get("slow") or None
        nd = health.get("near_deadline") or None
        key = (health["state"], health["condition"], tuple(health["failing_cases"]), bool(slow), bool(nd))
        if every or key != last:
            out.append(
                {
                    "at": iso(now),
                    "state": health["state"],
                    "condition": health["condition"],
                    "cause": health["cause"],
                    "failing_cases": health["failing_cases"],
                    "recovering": health["recovering"],
                    "slow": {"since": slow["since"], "median_s": slow["median_s"], "baseline_p50_s": slow["baseline_p50_s"]} if slow else None,
                    "near_deadline": {
                        "since": nd["since"],
                        "max_s": nd["max_s"],
                        "max_build": nd["max_build"],
                        "runs": nd["runs"],
                        "deadline_s": nd["deadline_s"],
                        "headroom_s": nd.get("headroom_s", max(0, nd["deadline_s"] - nd["max_s"])),
                        "kills": nd.get("kills", 0),
                        "max_killed": nd.get("max_killed", False),
                    } if nd else None,
                }
            )
            last = key
    return out


def format_timeline(entries: list[dict]) -> str:
    lines = []
    for entry in entries:
        flag = " (recovering)" if entry["recovering"] else ""
        slow = entry.get("slow")
        if slow:
            flag += f" (slow since {slow['since']}: median {slow['median_s'] // 60} min against {slow['baseline_p50_s'] // 60})"
        nd = entry.get("near_deadline")
        if nd:
            flag += f" (near deadline since {nd['since']}: slowest run {minutes_text(nd['max_s'])} min, {near_deadline_headroom_text(nd)})"
        lines.append(f"{entry['at']}  {entry['state']:<8}  {entry['cause']}{flag}")
    return "\n".join(lines)


def trim(data: dict, start: datetime, end: datetime, source: str) -> dict:
    """A data.json reduced to the fields this module reads, for a fixture.

    Runs that finished in [start, end); per run build_id, pr, started,
    finished, result, duration_s and tasks, plus how the build ended
    (has_build_log, the pod_* trio, merge_conflict) and eval_verdict when the
    source recorded them; per task
    name, result and reps; per rep result and the first TRIM_REASON_CHARS of
    the reason (null for passing reps, as the collector writes them).
    """
    runs = []
    for run in data.get("runs") or []:
        finished = parse_iso(run.get("finished"))
        if finished is None or not (start <= finished < end):
            continue
        tasks = []
        for task in run.get("tasks") or []:
            trimmed = {"name": task.get("name"), "result": task.get("result")}
            if task.get("reps") is not None:
                trimmed["reps"] = [
                    {
                        "result": rep.get("result"),
                        "reason": (rep.get("reason") or None) and rep["reason"][:TRIM_REASON_CHARS],
                    }
                    for rep in task["reps"]
                ]
            tasks.append(trimmed)
        entry = {
            "build_id": run.get("build_id"),
            "pr": run.get("pr"),
            "started": run.get("started"),
            "finished": run.get("finished"),
            "result": run.get("result"),
            "duration_s": run.get("duration_s"),
            "tasks": tasks,
        }
        if tiers.TIER_KEY in run:
            # Kept as written so a fixture cut from a two-tier data.json
            # replays the same filter the live tick applies.
            entry[tiers.TIER_KEY] = run[tiers.TIER_KEY]
        for key in ENDED_FIELDS + SUITE_FIELDS:
            if key in run:
                entry[key] = run[key]
        runs.append(entry)
    runs.sort(key=lambda run: run["finished"])
    return {
        "schema_version": data.get("schema_version"),
        "generated_at": data.get("generated_at"),
        "trimmed": {
            "source": source,
            "from": iso(start),
            "to": iso(end),
            "reason_chars": TRIM_REASON_CHARS,
            "fields": "the fields scripts/eval_dashboard/health.py reads; see SCHEMA.md, Fixtures",
        },
        "runs": runs,
    }


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def parse_step(text: str) -> timedelta:
    match = STEP_RE.fullmatch(text.strip())
    if not match:
        raise argparse.ArgumentTypeError(f"step must look like 30m or 1h, got {text!r}")
    amount, unit = int(match.group(1)), match.group(2)
    return timedelta(minutes=amount) if unit == "m" else timedelta(hours=amount)


def parse_when(text: str) -> datetime:
    parsed = parse_iso(text)
    if parsed is None:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 timestamp: {text!r}")
    return parsed


def load_json(path: pathlib.Path | None) -> dict | None:
    """A JSON object from `path`, gzip-compressed when the name ends in .gz
    (how the replay fixture is stored); None when missing or unreadable."""
    if path is None or not path.is_file():
        return None
    try:
        if path.suffix == GZIP_SUFFIX:
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                loaded = json.load(handle)
        else:
            loaded = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        print(f"warning: {path}: {exc}; ignoring", file=sys.stderr)
        return None
    return loaded if isinstance(loaded, dict) else None


def write_text(path: pathlib.Path, text: str) -> None:
    """`text` to `path`, gzip-compressed when the name ends in .gz."""
    if path.suffix == GZIP_SUFFIX:
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            handle.write(text)
    else:
        path.write_text(text)


def build_roster(args) -> Roster:
    if args.roster_history:
        history = json.loads(pathlib.Path(args.roster_history).read_text())
        return Roster.from_history(history)
    if args.admitted is not None:
        return Roster.fixed(name for name in args.admitted.split(",") if name)
    return Roster.from_file(args.blocking_roster)


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", type=pathlib.Path, required=True, help="data.json (schema v1)")
    parser.add_argument("--prev", type=pathlib.Path, help="the previous health.json (missing is fine)")
    parser.add_argument("--posted-state", type=pathlib.Path, help="post_health.py's state file, for the tracking issue it filed (missing is fine)")
    parser.add_argument("--out", type=pathlib.Path, help="where to write health.json (default: stdout)")
    parser.add_argument(
        "--now",
        type=parse_when,
        help="evaluate as of this time and skip the staleness check (default: data.json's generated_at, aged against the wall clock)",
    )
    parser.add_argument("--fixture-status", type=pathlib.Path, help="optional fixtures.json to surface in metrics")
    parser.add_argument("--pool-pressure", type=pathlib.Path, help="the pool-pressure periodic's pool-pressure.json, for rule 8 (missing is fine)")
    parser.add_argument("--vertex-429", type=pathlib.Path, help="vertex_429.py's reading of the pool's Vertex 429 rate, for rule 2 (missing is fine)")
    parser.add_argument("--fixture-state", type=pathlib.Path, help="the hourly fleet scan's fixture-state.json, for the fixture_drift condition (missing is fine)")
    parser.add_argument("--pool-state", type=pathlib.Path, help="the hourly pool scan's pool-state.json, for the pool_drift condition (missing is fine)")
    parser.add_argument("--periodics-dir", type=pathlib.Path, help="the directory periodics.py fetch wrote, one <job>.json per watched Prow periodic (missing is fine)")
    parser.add_argument("--case-notes", type=pathlib.Path, default=DEFAULT_CASE_NOTES, help="case-notes.yaml for tracking issues")
    roster = parser.add_mutually_exclusive_group()
    roster.add_argument("--admitted", help="comma-separated admitted roster (default: hack/eval/blocking-roster.txt)")
    roster.add_argument("--roster-history", help="JSON [{since, admitted[]}] of roster eras, for replay over history")
    parser.add_argument("--blocking-roster", "--ci-eval-script", dest="blocking_roster", type=pathlib.Path, default=BLOCKING_ROSTER_FILE, help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--replay", action="store_true", help="walk the data as if the job had run every --step; print the timeline")
    mode.add_argument("--trim", action="store_true", help="write a fixture: the runs in [--from, --to) reduced to the fields read here")
    parser.add_argument("--step", type=parse_step, default=REPLAY_STEP, help="replay tick (default 30m)")
    parser.add_argument("--from", dest="start", type=parse_when, help="replay/trim start (default: first run)")
    parser.add_argument("--to", dest="end", type=parse_when, help="replay/trim end (default: last run)")
    parser.add_argument("--every", action="store_true", help="replay: print every tick, not only changes")
    parser.add_argument("--json", action="store_true", help="replay: print the timeline as JSON")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    data = load_json(args.data)
    if data is None:
        print(f"ERROR: {args.data} is not a readable JSON object", file=sys.stderr)
        return 1
    roster = build_roster(args)
    notes = load_case_notes(args.case_notes)

    if args.trim:
        if not (args.start and args.end):
            print("ERROR: --trim needs --from and --to", file=sys.stderr)
            return 1
        source = f"{args.data.name} generated_at {data.get('generated_at')}"
        text = json.dumps(trim(data, args.start, args.end, source), separators=(",", ":")) + "\n"
    elif args.replay:
        entries = timeline(replay(data, args.step, roster, args.start, args.end, notes), every=args.every)
        text = json.dumps(entries, indent=2) + "\n" if args.json else format_timeline(entries) + "\n"
    else:
        wall_clock = datetime.now(UTC)
        now = args.now or parse_iso(data.get("generated_at")) or wall_clock
        health = adjudicate(
            data,
            now,
            load_json(args.prev),
            roster,
            load_json(args.fixture_status),
            notes,
            wall_clock=None if args.now else wall_clock,
            posted=load_json(args.posted_state),
            pool_pressure=load_json(args.pool_pressure),
            vertex_429=load_json(args.vertex_429),
            fixture_state_doc=load_json(args.fixture_state),
            pool_state_doc=load_json(args.pool_state),
            periodics_readings=periodics.load_readings(args.periodics_dir),
        )
        text = json.dumps(health, indent=2) + "\n"

    if args.out:
        write_text(args.out, text)
        print(f"wrote {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

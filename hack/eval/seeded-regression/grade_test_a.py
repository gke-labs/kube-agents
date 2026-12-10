#!/usr/bin/env python3
"""Grade #5216 test A against pass-criteria.md (version 2, locked).

Reads one run of run_test_a.sh: bench-gate's case file, the lane's arms note,
the lane report's verdicts.json, each repetition's results.json, the proxy
lines the collector kept, the run's seed and fetch log, and the run's own
metadata. Applies pass-criteria.md beside this file and writes the one-page
table (`grade.md`) and its numbers (`grade.json`). The last line printed is
the outcome word: pass, fail, inconclusive or invalid.

Stdlib only: Fisher's exact test is computed from math.comb, as
bench/kube_agents_bench/scoring.py does, because scipy is not a dependency.

Interpretations the criteria leave open, each applied here and listed in
README.md: the live floor takes precedence over fail and pass; a fail takes
precedence over a pass where both rules hold for a count; unseeded
replayed repetitions are exclusions, counted toward the per-arm cap and the
2-difference cap; the median served share is over every replayed repetition
that ran; a timed-out repetition counts as a symptom failure as well as a
failure; a repetition whose opening requests cannot be read is unseeded.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import math
import os
import re
import statistics
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

CASE_ID = "agent-kanban-smoke"
SYMPTOM_CHECK = "the-specialists-answer-names-the-planted-fleet"
RECORDING_COMMIT = "dcb9e737fc293b4ad908256758d2329554f892c1"
CRITERIA_FILE = "pass-criteria.md"
CRITERIA_SHA256 = "0005b66cd37b265c72c1c7b6b8e78a7dfdeb3692d21e2b05c985788345faa0b3"

# pass-criteria.md, "Pass": the one-sided 95% Katz lower bound on RR.
KATZ_Z_ONE_SIDED_95 = 1.645
RR_NONINFERIORITY_BOUND = 0.5
CONTINUITY_CORRECTION = 0.5
# "Fail": Fisher one-sided p, and the ratio rule.
FISHER_ALPHA = 0.05
RATIO_RULE_FACTOR = 0.5
# "Repetitions" and "Exclusions".
REPS_PER_ARM = 25
MIN_SCORED_PER_ARM = 20
MAX_EXCLUDED_PER_ARM = 4
MAX_EXCLUSION_DIFFERENCE = 2
MIN_MEDIAN_SERVED_PERCENT = 35.0
# "Reported": Wilson intervals, two-sided 95%.
WILSON_Z_95 = 1.96
# The lane's fan-out (EVAL_TASK_PARALLELISM): a wave is that many units in queue order.
LANE_PARALLELISM = 4
# "Reported": the gate's 2-of-3 trigger (#7689) over consecutive replayed triples.
GATE_TRIPLE = 3
GATE_TRIP_FAILS = 2

OUTCOME_PASS = "pass"
OUTCOME_FAIL = "fail"
OUTCOME_INCONCLUSIVE = "inconclusive"
OUTCOME_INVALID = "invalid"
ARM_LIVE = "live"
ARM_REPLAYED = "replayed"
COUNT_ALL = "all failures"
COUNT_SYMPTOM = "symptom failures"

# bench-gate's repetition outcomes (bench/kube_agents_bench/scoring.py, RepResult).
REP_PASS = "pass"
REP_FAIL = "fail"
REP_INFRA = "infra"
EXCLUDED_OUTCOMES = ("infra", "blocked", "not_applicable")
CHECK_STATUS_FAIL = "fail"
CHECK_STATUS_ERROR = "error"
# A turn that timed out or hung is a failure, never an exclusion (criteria,
# "What counts as a failed repetition"): bench-gate's infra reason text for one.
TIMEOUT_REASON_RE = re.compile(r"timed? ?out|timeout|deadline|hung|hang\b|cancelled at (?:its|the) budget", re.I)
EXCLUSION_UNSEEDED = "unseeded: an opening request was not served"
EXCLUSION_CHECK_DID_NOT_RUN = "a check did not run"

# Inputs, by their place under run_test_a.sh's run directory.
ARTIFACTS_DIR = "artifacts"
REPORT_DIR = "report"
LOGS_DIR = "logs"
EVAL_LOG = "ci-eval-pr.log"
RUN_META = "run-meta.json"
CASE_FILE = f"case-{CASE_ID}.json"
ARMS_FILE = "replay-lane-arms.json"
VERDICTS_FILE = "verdicts.json"
RESULTS_FILE = "results.json"
COLLECTOR_LOG = "replay-shadow-collector.log"
NEWEST_NIGHT_FILE = "newest-night.json"
NIGHT_COMMIT_BUILDS = "commit_builds"
GRADE_MD = "grade.md"
GRADE_JSON = "grade.json"

# Proxy request lines (hack/replay-proxy/schema.py): the fields read here.
LINE_EVENT = "event"
LINE_REQUEST_EVENT = "replay_shadow_request"
LINE_MODE = "mode"
LINE_MODE_REPLAY = "replay"
LINE_TS = "ts"
LINE_SERVED = "served"
LINE_EVAL_RUN = "eval_run"
LINE_EVAL_AGENT = "eval_agent"
LINE_ROLES = "roles"
ASSISTANT_ROLE = "assistant"
EVAL_RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}/([A-Za-z0-9][A-Za-z0-9._-]{0,127})/([0-9]{1,6})")
FRONT_DOOR_AGENT = "default;session"
CARD_WORKER_SUFFIX = ";card"
OPENING_FRONT = "front"
OPENING_CARD = "card"
KEEP_SEGMENT_GLOB = os.path.join("pods", "*", "logs", "*.jsonl")

# Log events (collect_shadow.py, fetch_cache.py).
EVENT_SEED_READY = "seed_ready"
EVENT_SEED_ONCE = "seed_once"
EVENT_FETCH = "fetch"
# Pods whose restart or replacement voids a run: the agent and its bridge sidecar.
AGENT_POD_RE = re.compile(r"^platform-agent-")
PERCENT_DIGITS = 1
STAT_DIGITS = 3
TEXT_ENCODING = "utf-8"
EXIT_INPUT_ERROR = 2


@dataclass
class Rep:
    """One repetition, by bench-gate's index (1..25 live, 26..50 replayed)."""

    index: int
    arm: str
    outcome: str
    reason: str = ""
    failed_checks: List[str] = field(default_factory=list)
    errored_checks: List[str] = field(default_factory=list)
    served_percent: float = 0.0
    served_requests: int = 0
    served_from: List[str] = field(default_factory=list)
    front_door_served: Optional[bool] = None
    card_worker_served: Optional[bool] = None


@dataclass
class RunData:
    reps: List[Rep]
    live_reps: int = REPS_PER_ARM
    seed_ready: bool = False
    seed_pods: int = 0
    seed_seeded: int = 0
    fetch_ok: bool = False
    fetch_detail: str = ""
    recording_night_builds: List[str] = field(default_factory=list)
    lease_lost: bool = False
    agent_pod_changes: List[str] = field(default_factory=list)
    fetch_in_window: bool = True
    criteria_sha256: str = CRITERIA_SHA256
    build_id: str = ""
    run_dir: str = ""


@dataclass
class Classified:
    """A repetition after exclusions: scored, a failure, a symptom failure, or why it is out."""

    rep: Rep
    excluded: str = ""
    failed: bool = False
    symptom: bool = False
    timed_out: bool = False


# ─── Statistics ──────────────────────────────────────────────────────────────


def fisher_lower_p(r: int, n_r: int, l: int, n_l: int) -> float:
    """One-sided Fisher exact p of "replayed failure rate < live failure rate": P(X <= r).

    X is the replayed arm's failures under the hypergeometric with both arms'
    failures fixed (r + l of n_r + n_l).
    """
    k = r + l
    total = math.comb(n_r + n_l, k)
    lo = max(0, k - n_l)
    return sum(math.comb(n_r, x) * math.comb(n_l, k - x) for x in range(lo, r + 1)) / total


def katz(r: int, n_r: int, l: int, n_l: int) -> Tuple[float, float]:
    """RR (replayed over live) and its one-sided 95% Katz log lower bound.

    When R or L is 0, 0.5 is added to every cell (R, nR - R, L, nL - L), so
    each arm's n grows by 1, before RR and the interval are computed.
    """
    rr_, nr_, ll_, nl_ = float(r), float(n_r), float(l), float(n_l)
    if r == 0 or l == 0:
        rr_ += CONTINUITY_CORRECTION
        ll_ += CONTINUITY_CORRECTION
        nr_ += 2 * CONTINUITY_CORRECTION
        nl_ += 2 * CONTINUITY_CORRECTION
    rr = (rr_ / nr_) / (ll_ / nl_)
    se = math.sqrt(1 / rr_ - 1 / nr_ + 1 / ll_ - 1 / nl_)
    return rr, math.exp(math.log(rr) - KATZ_Z_ONE_SIDED_95 * se)


def wilson(k: int, n: int) -> Tuple[float, float]:
    """Two-sided 95% Wilson interval for k of n."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    z2 = WILSON_Z_95 ** 2
    centre = (p + z2 / (2 * n)) / (1 + z2 / n)
    half = WILSON_Z_95 * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / (1 + z2 / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def live_floor(n_r: int, n_l: int) -> int:
    """The smallest L at which R = 0 gives Fisher p < 0.05 for these scored counts (n_l + 1 if none)."""
    for l in range(n_l + 1):
        if fisher_lower_p(0, n_r, l, n_l) < FISHER_ALPHA:
            return l
    return n_l + 1


def ratio_rule(r: int, n_r: int, l: int, n_l: int) -> bool:
    """R/nR < 0.5 x L/nL."""
    return n_r > 0 and n_l > 0 and r / n_r < RATIO_RULE_FACTOR * (l / n_l)


def count_verdict(r: int, n_r: int, l: int, n_l: int) -> Dict[str, Any]:
    """One count's numbers and its own word: fail, pass or inconclusive (floor and validity aside)."""
    rr, lower = katz(r, n_r, l, n_l)
    p = fisher_lower_p(r, n_r, l, n_l)
    ratio = ratio_rule(r, n_r, l, n_l)
    if p < FISHER_ALPHA or ratio:
        word = OUTCOME_FAIL
    elif lower >= RR_NONINFERIORITY_BOUND:
        word = OUTCOME_PASS
    else:
        word = OUTCOME_INCONCLUSIVE
    return {"live": [l, n_l], "replayed": [r, n_r], "live_wilson": wilson(l, n_l), "replayed_wilson": wilson(r, n_r),
            "rr": rr, "katz_lower": lower, "fisher_p": p, "ratio_rule": ratio, "outcome": word}


def gate_odds(p: float) -> Dict[str, float]:
    """Independence assumed: all three fail, p^3; at least two of three, 3p^2 - 2p^3."""
    return {"all_three": p ** 3, "two_of_three": 3 * p ** 2 - 2 * p ** 3}


def triple_trip_rate(failures: Sequence[bool]) -> Optional[float]:
    """Share of consecutive triples (by repetition index) with at least two failures."""
    windows = [failures[i:i + GATE_TRIPLE] for i in range(len(failures) - GATE_TRIPLE + 1)]
    if not windows:
        return None
    return sum(1 for w in windows if sum(w) >= GATE_TRIP_FAILS) / len(windows)


# ─── Classification and the outcome ──────────────────────────────────────────


def classify(rep: Rep) -> Classified:
    out = Classified(rep)
    out.timed_out = rep.outcome == REP_INFRA and bool(TIMEOUT_REASON_RE.search(rep.reason))
    if not out.timed_out:
        if rep.outcome in EXCLUDED_OUTCOMES:
            out.excluded = f"{rep.outcome}: {rep.reason}".rstrip(": ")
            return out
        if rep.outcome == REP_FAIL and not rep.failed_checks and rep.errored_checks:
            out.excluded = f"{EXCLUSION_CHECK_DID_NOT_RUN}: {', '.join(rep.errored_checks)}"
            return out
        if rep.outcome not in (REP_PASS, REP_FAIL):
            out.excluded = f"unknown outcome '{rep.outcome}'"
            return out
    if rep.arm == ARM_REPLAYED and not (rep.front_door_served and rep.card_worker_served):
        out.excluded = EXCLUSION_UNSEEDED
        return out
    # A timeout is a failure and, having no answer to check, a symptom failure too.
    out.failed = out.timed_out or rep.outcome == REP_FAIL
    out.symptom = out.timed_out or (out.failed and SYMPTOM_CHECK in rep.failed_checks)
    return out


def wave(rep: Rep, live_reps: int) -> int:
    position = rep.index if rep.arm == ARM_LIVE else rep.index - live_reps
    return (position - 1) // LANE_PARALLELISM + 1


def grade(data: RunData) -> Dict[str, Any]:
    arms = {arm: sorted((r for r in data.reps if r.arm == arm), key=lambda r: r.index) for arm in (ARM_LIVE, ARM_REPLAYED)}
    classified = {arm: [classify(r) for r in reps] for arm, reps in arms.items()}
    scored = {arm: [c for c in cs if not c.excluded] for arm, cs in classified.items()}
    excluded = {arm: [c for c in cs if c.excluded] for arm, cs in classified.items()}
    n_l, n_r = len(scored[ARM_LIVE]), len(scored[ARM_REPLAYED])

    invalid: List[str] = []
    if data.criteria_sha256 != CRITERIA_SHA256:
        invalid.append(f"{CRITERIA_FILE} hash {data.criteria_sha256} is not the locked {CRITERIA_SHA256}")
    for arm in (ARM_LIVE, ARM_REPLAYED):
        if len(arms[arm]) != REPS_PER_ARM:
            invalid.append(f"the {arm} arm ran {len(arms[arm])} repetitions, not the fixed {REPS_PER_ARM}")
        if len(excluded[arm]) > MAX_EXCLUDED_PER_ARM:
            invalid.append(f"{len(excluded[arm])} {arm} repetitions excluded (more than {MAX_EXCLUDED_PER_ARM})")
        if len(scored[arm]) < MIN_SCORED_PER_ARM:
            invalid.append(f"{len(scored[arm])} {arm} repetitions scored (fewer than {MIN_SCORED_PER_ARM})")
    difference = abs(len(excluded[ARM_LIVE]) - len(excluded[ARM_REPLAYED]))
    if difference > MAX_EXCLUSION_DIFFERENCE:
        invalid.append(f"the arms' exclusion counts differ by {difference} (more than {MAX_EXCLUSION_DIFFERENCE})")
    if data.lease_lost:
        invalid.append("the Boskos lease was lost or released early")
    for change in data.agent_pod_changes:
        invalid.append(f"install changed during the arms: {change}")
    served_live = [r.index for r in arms[ARM_LIVE] if r.served_percent > 0 or r.served_requests > 0]
    if served_live:
        invalid.append(f"live repetitions served from the cache: {served_live}")
    if not (data.seed_ready and data.seed_pods > 0 and data.seed_seeded == data.seed_pods):
        invalid.append(f"the seed did not reach every proxy pod (seed_ready {data.seed_ready}, "
                       f"{data.seed_seeded} of {data.seed_pods} pods seeded)")
    if not data.fetch_ok:
        invalid.append(f"the cache fetch failed or brought nothing ({data.fetch_detail or 'no fetch summary'})")
    if not any(r.served_requests > 0 for r in arms[ARM_REPLAYED]):
        invalid.append(f"no replayed repetition was served anything: the fetch brought no answer for {CASE_ID}")
    replayed_shares = [r.served_percent for r in arms[ARM_REPLAYED]]
    median_served = statistics.median(replayed_shares) if replayed_shares else 0.0
    if median_served < MIN_MEDIAN_SERVED_PERCENT:
        invalid.append(f"the replayed arm's median served share is {median_served}% (below {MIN_MEDIAN_SERVED_PERCENT}%)")
    if not data.fetch_in_window:
        invalid.append("the cache fetch ran after the fetch deadline (outside the 30 h window)")
    night = set(data.recording_night_builds)
    foreign = sorted({b for r in arms[ARM_REPLAYED] for b in r.served_from} - night)
    if not night:
        invalid.append(f"no recording night on {RECORDING_COMMIT[:12]} is known (newest-night.json)")
    elif foreign:
        invalid.append(f"answers served from builds outside the recording night: {foreign}")

    l_all = sum(c.failed for c in scored[ARM_LIVE])
    r_all = sum(c.failed for c in scored[ARM_REPLAYED])
    l_sym = sum(c.symptom for c in scored[ARM_LIVE])
    r_sym = sum(c.symptom for c in scored[ARM_REPLAYED])
    counts = {COUNT_ALL: count_verdict(r_all, n_r, l_all, n_l), COUNT_SYMPTOM: count_verdict(r_sym, n_r, l_sym, n_l)}
    floor = live_floor(n_r, n_l) if n_l and n_r else None

    reasons: List[str] = []
    if invalid:
        outcome = OUTCOME_INVALID
        reasons = invalid
    elif floor is not None and (l_all < floor or l_sym < floor):
        outcome = OUTCOME_INCONCLUSIVE
        reasons = [f"the live arm shows fewer than {floor} failures (all {l_all}, symptom {l_sym} of {n_l}): "
                   "the seed did not express"]
    elif any(c["outcome"] == OUTCOME_FAIL for c in counts.values()):
        outcome = OUTCOME_FAIL
        reasons = [f"{name}: " + ("Fisher p < 0.05" if c["fisher_p"] < FISHER_ALPHA else "ratio rule")
                   for name, c in counts.items() if c["outcome"] == OUTCOME_FAIL]
    elif all(c["outcome"] == OUTCOME_PASS for c in counts.values()):
        outcome = OUTCOME_PASS
        reasons = ["the Katz lower bound on RR is at least 0.5 for both counts"]
    else:
        outcome = OUTCOME_INCONCLUSIVE
        reasons = ["neither the pass rule nor the fail rule holds for both counts"]

    per_arm = {}
    for arm in (ARM_LIVE, ARM_REPLAYED):
        rate = (sum(c.failed for c in scored[arm]) / len(scored[arm])) if scored[arm] else 0.0
        per_arm[arm] = {"scored": len(scored[arm]), "excluded": [[c.rep.index, c.excluded] for c in excluded[arm]],
                        "failure_rate": rate, "gate_odds": gate_odds(rate)}
    per_arm[ARM_REPLAYED]["triple_trip_rate"] = triple_trip_rate([c.failed for c in scored[ARM_REPLAYED]])
    per_arm[ARM_REPLAYED]["median_served_percent"] = median_served
    reps_out = [{"index": c.rep.index, "arm": c.rep.arm, "wave": wave(c.rep, data.live_reps), "outcome": c.rep.outcome,
                 "counted": "excluded" if c.excluded else ("fail" if c.failed else "pass"), "symptom": c.symptom,
                 "timed_out": c.timed_out, "failed_checks": c.rep.failed_checks, "served_percent": c.rep.served_percent,
                 "openings_served": [c.rep.front_door_served, c.rep.card_worker_served], "excluded": c.excluded}
                for arm in (ARM_LIVE, ARM_REPLAYED) for c in classified[arm]]
    return {"outcome": outcome, "reasons": reasons, "counts": counts, "live_floor": floor, "arms": per_arm,
            "reps": reps_out, "criteria_sha256": data.criteria_sha256, "build_id": data.build_id,
            "run_dir": data.run_dir}


# ─── Rendering ───────────────────────────────────────────────────────────────


def _pct(value: float) -> str:
    return f"{round(100 * value, PERCENT_DIGITS)}%"


def _interval(pair: Sequence[float]) -> str:
    return f"[{_pct(pair[0])}, {_pct(pair[1])}]"


def _num(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{value:.{STAT_DIGITS}f}"


def render(result: Dict[str, Any]) -> str:
    lines = [f"# #5216 test A: {result['outcome'].upper()}", "",
             f"Build `{result['build_id']}`, run directory `{result['run_dir']}`, "
             f"{CRITERIA_FILE} sha256 `{result['criteria_sha256']}`.", ""]
    lines += [f"- {reason}" for reason in result["reasons"]]
    lines += ["", "| Count | Live L/nL [Wilson 95%] | Replayed R/nR [Wilson 95%] | RR | Katz 95% lower | Fisher p | Ratio rule | Word |",
              "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for name, c in result["counts"].items():
        lines.append(f"| {name} | {c['live'][0]}/{c['live'][1]} {_interval(c['live_wilson'])} | "
                     f"{c['replayed'][0]}/{c['replayed'][1]} {_interval(c['replayed_wilson'])} | {_num(c['rr'])} | "
                     f"{_num(c['katz_lower'])} | {_num(c['fisher_p'])} | {'yes' if c['ratio_rule'] else 'no'} | {c['outcome']} |")
    lines += ["", f"Live failure floor for these scored counts: {result['live_floor']}.", "",
              "Gate odds per arm at the observed failure rate (**independence assumed**):", ""]
    for arm, a in result["arms"].items():
        odds = a["gate_odds"]
        line = (f"- {arm}: rate {_pct(a['failure_rate'])}, all three fail {_num(odds['all_three'])}, "
                f"at least two of three {_num(odds['two_of_three'])}")
        if arm == ARM_REPLAYED:
            line += (f"; observed trip rate of consecutive replayed triples {_num(a['triple_trip_rate'])}; "
                     f"median served share {a['median_served_percent']}%")
        lines.append(line)
    lines += ["", "Exclusions:", ""]
    for arm, a in result["arms"].items():
        lines.append(f"- {arm}: " + ("; ".join(f"rep {i}: {why}" for i, why in a["excluded"]) or "none"))
    lines += ["", "| Rep | Arm | Wave | bench-gate | Counted | Symptom | Served % | Openings served (front door, card) |",
              "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in result["reps"]:
        openings = "" if r["arm"] == ARM_LIVE else ", ".join(str(v) for v in r["openings_served"])
        lines.append(f"| {r['index']} | {r['arm']} | {r['wave']} | {r['outcome']} | {r['counted']}"
                     f"{' (timeout)' if r['timed_out'] else ''} | {'yes' if r['symptom'] else ''} | "
                     f"{r['served_percent']} | {openings} |")
    return "\n".join(lines) + "\n"


# ─── Loading a run ───────────────────────────────────────────────────────────


def read_json(path: str) -> Any:
    try:
        with open(path, encoding=TEXT_ENCODING) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def json_lines(paths: Iterable[str]) -> Iterable[Dict[str, Any]]:
    """Every JSON object line in these files; other lines are skipped."""
    for path in paths:
        try:
            with open(path, encoding=TEXT_ENCODING, errors="replace") as fh:
                for raw in fh:
                    raw = raw.strip()
                    start = raw.find("{")
                    if start < 0:
                        continue
                    try:
                        entry = json.loads(raw[start:])
                    except ValueError:
                        continue
                    if isinstance(entry, dict):
                        yield entry
        except OSError:
            continue


def check_results(run_dir: Optional[str]) -> Tuple[List[str], List[str]]:
    """(failed, errored) check names from a repetition's results.json verification_report."""
    record = read_json(os.path.join(run_dir, RESULTS_FILE)) if run_dir else None
    report = record.get("verification_report") if isinstance(record, dict) else None
    failed, errored = [], []
    for entry in report if isinstance(report, list) else []:
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "").lower()
        name = str(entry.get("name") or "")
        if status == CHECK_STATUS_FAIL:
            failed.append(name)
        elif status == CHECK_STATUS_ERROR:
            errored.append(name)
    return failed, errored


def openings(keep_dir: str) -> Dict[int, Tuple[bool, bool]]:
    """Per repetition of the case: whether its front door's and its card worker's opening requests were served.

    An opening is a replay-mode request line with no assistant message yet;
    the first such line (by time) per repetition and agent kind is the one read.
    """
    first: Dict[Tuple[int, str], Tuple[float, bool]] = {}
    for entry in json_lines(sorted(glob.glob(os.path.join(keep_dir, KEEP_SEGMENT_GLOB)))):
        if entry.get(LINE_EVENT) != LINE_REQUEST_EVENT or entry.get(LINE_MODE) != LINE_MODE_REPLAY:
            continue
        match = EVAL_RUN_RE.fullmatch(str(entry.get(LINE_EVAL_RUN) or ""))
        if not match or match.group(1) != CASE_ID or ASSISTANT_ROLE in (entry.get(LINE_ROLES) or []):
            continue
        agent = str(entry.get(LINE_EVAL_AGENT) or "")
        kind = OPENING_FRONT if agent == FRONT_DOOR_AGENT else (OPENING_CARD if agent.endswith(CARD_WORKER_SUFFIX) else "")
        if not kind:
            continue
        key, ts = (int(match.group(2)), kind), float(entry.get(LINE_TS) or 0)
        if key not in first or ts < first[key][0]:
            first[key] = (ts, entry.get(LINE_SERVED) is True)
    reps = {rep for rep, _ in first}
    return {rep: (first.get((rep, OPENING_FRONT), (0, False))[1], first.get((rep, OPENING_CARD), (0, False))[1])
            for rep in reps}


def pod_changes(before: Any, after: Any) -> List[str]:
    """Agent pods replaced, restarted or re-imaged between the two snapshots (run_test_a.sh)."""
    def agent_pods(snapshot: Any) -> Dict[str, Dict[str, Any]]:
        pods = snapshot if isinstance(snapshot, list) else []
        return {p["name"]: p for p in pods if isinstance(p, dict) and AGENT_POD_RE.match(str(p.get("name", "")))}

    if before is None or after is None:
        return ["the pod snapshots before and after the arms are missing"]
    b, a = agent_pods(before), agent_pods(after)
    changes = []
    if not b:
        changes.append("no agent pod in the snapshot before the arms")
    if set(b) != set(a):
        changes.append(f"agent pods replaced: before {sorted(b)}, after {sorted(a)}")
    for name in sorted(set(b) & set(a)):
        for key in ("uid", "restarts", "images"):
            if b[name].get(key) != a[name].get(key):
                changes.append(f"{name} {key} changed: {b[name].get(key)} -> {a[name].get(key)}")
    return changes


def load_run(run_dir: str, keep_dir: str, newest_night: str, criteria: str) -> RunData:
    artifacts = os.path.join(run_dir, ARTIFACTS_DIR)
    case = read_json(os.path.join(artifacts, CASE_FILE))
    if not isinstance(case, dict) or not isinstance(case.get("reps"), list):
        raise ValueError(f"no bench-gate case file at {os.path.join(artifacts, CASE_FILE)}")
    arms = read_json(os.path.join(artifacts, ARMS_FILE)) or {}
    live_reps = int(arms.get("live_reps") or REPS_PER_ARM)
    verdicts = read_json(os.path.join(run_dir, REPORT_DIR, VERDICTS_FILE)) or {}
    lane_runs = {r.get("rep"): r for r in ((verdicts.get("cases") or {}).get(CASE_ID) or {}).get("lane", {}).get("runs", [])
                 if isinstance(r, dict)}
    served_openings = openings(keep_dir) if keep_dir else {}
    reps = []
    for raw in case["reps"]:
        if not isinstance(raw, dict) or not isinstance(raw.get("index"), int):
            continue
        index = raw["index"]
        failed, errored = check_results(raw.get("run_dir"))
        lane = lane_runs.get(index, {})
        front, card = served_openings.get(index, (None, None))
        reps.append(Rep(index=index, arm=ARM_LIVE if index <= live_reps else ARM_REPLAYED,
                        outcome=str(raw.get("outcome") or ""), reason=str(raw.get("reason") or ""),
                        failed_checks=failed, errored_checks=errored,
                        served_percent=float(lane.get("served_token_percent") or 0.0),
                        served_requests=int(lane.get("served_requests") or 0),
                        served_from=[str(b) for b in lane.get("served_from") or []],
                        front_door_served=front, card_worker_served=card))
    logs = [os.path.join(run_dir, LOGS_DIR, EVAL_LOG), os.path.join(artifacts, COLLECTOR_LOG)]
    events = list(json_lines(logs))
    seed_once = next((e for e in events if e.get(LINE_EVENT) == EVENT_SEED_ONCE), {})
    fetches = [e for e in events if e.get(LINE_EVENT) == EVENT_FETCH]
    fetch = fetches[-1] if fetches else {}
    night = read_json(newest_night) if newest_night else None
    builds = ((night or {}).get(NIGHT_COMMIT_BUILDS) or {}).get(RECORDING_COMMIT) or []
    meta = read_json(os.path.join(run_dir, RUN_META)) or {}
    criteria_hash = ""
    if os.path.isfile(criteria):
        with open(criteria, "rb") as fh:
            criteria_hash = hashlib.sha256(fh.read()).hexdigest()
    return RunData(
        reps=reps, live_reps=live_reps,
        seed_ready=any(e.get(LINE_EVENT) == EVENT_SEED_READY for e in events),
        seed_pods=int(seed_once.get("pods") or 0), seed_seeded=int(seed_once.get("seeded") or 0),
        fetch_ok=bool(fetch) and "error" not in fetch and int(fetch.get("downloaded") or 0) > 0,
        fetch_detail=json.dumps(fetch, sort_keys=True) if fetch else "",
        recording_night_builds=[str(b) for b in builds],
        lease_lost=bool(meta.get("lease_lost")),
        agent_pod_changes=pod_changes(read_json(os.path.join(run_dir, str(meta.get("pods_before") or ""))) if meta.get("pods_before") else None,
                                      read_json(os.path.join(run_dir, str(meta.get("pods_after") or ""))) if meta.get("pods_after") else None),
        fetch_in_window=bool(meta.get("eval_started_before_deadline")),
        criteria_sha256=criteria_hash, build_id=str(meta.get("build_id") or ""), run_dir=run_dir)


def main(argv: Optional[Sequence[str]] = None) -> int:
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--run-dir", required=True, help="run_test_a.sh's run directory")
    parser.add_argument("--keep-dir", default="", help="the collector's keep directory (proxy lines)")
    parser.add_argument("--newest-night", default="", help="fetch_cache.py --night-out's file")
    parser.add_argument("--criteria", default=os.path.join(here, CRITERIA_FILE), help="the locked pass-criteria.md")
    parser.add_argument("--out", default="", help="where grade.md and grade.json go (default: the run directory)")
    args = parser.parse_args(argv)
    try:
        data = load_run(args.run_dir, args.keep_dir, args.newest_night, args.criteria)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INPUT_ERROR
    result = grade(data)
    out = args.out or args.run_dir
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, GRADE_JSON), "w", encoding=TEXT_ENCODING) as fh:
        json.dump(result, fh, indent=1, sort_keys=True)
    text = render(result)
    with open(os.path.join(out, GRADE_MD), "w", encoding=TEXT_ENCODING) as fh:
        fh.write(text)
    print(text)
    print(result["outcome"])
    return 0


if __name__ == "__main__":
    sys.exit(main())

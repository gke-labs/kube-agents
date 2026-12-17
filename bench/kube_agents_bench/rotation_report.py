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

"""Compare the setups of one model-rotation cycle, case family by case family.

The model rotation (``docs/eval-gate-roster.md``, "The model rotation") runs the
nightly's cases on another agent model setup each night and publishes nothing:
its record is each build's artifacts in the log bucket. This reads those
artifacts, already copied to disk, and writes one comparison per cycle:

    bench-rotation-report --out-dir OUT [--prices PRICES.json] [--serving SERVING.json]
        [--repo REPO] [--tasks-dir TASKS] BUILD_DIR...

A build directory is a build's root or its ``artifacts/`` directory. It holds
``eval-verdict.json`` (``bench-gate suite``'s verdict, which names the setup in
each case's ``agent``) and ``release-under-test.json``; each repetition's
``results.json`` is read from the ``run_*`` directory its verdict names. Every
build must have run the same release, or the comparison would measure code as
well as models, and the command refuses. A build that cannot be measured is
listed under "Builds not measured" with its reason and counted nowhere else: no
verdict (a skip night, or a stop before the lease), no
case naming a setup, or no ``release-under-test.json``, without which it cannot
be shown to have run the cycle's release. A path that is not a directory is
refused. When two builds hold the same setup, cycle, night and case (a Rerun),
the build named later on the command line replaces the earlier one's
repetitions, and the report says so; a build whose release file names no night
is never matched.

Per setup it reports pass rate and mean judged outcome score per case family,
time to first reply, the seconds spent waiting on the model, wall clock, tokens,
list-price spend, the cause of every repetition that did not pass, and the first
error line of those it could not attribute to the model. Passed, failed and
forbidden-action repetitions count toward a rate and the latency rows; every
other measured repetition (infrastructure, other blocked, an unknown outcome,
and every repetition of an ``expected_fail`` case) is set aside. Tokens, spend
and causes cover all measured repetitions; a ``not_applicable`` one counts in
none of those, only in "not measured" when its case is. A case that reads a fleet role the release's fleet does
not share with main is counted as not measured, as the roster doc says. Its
roles come from the case's task file at the release's commit, read with
``git show`` in ``--repo``; when that commit is not there, from ``--tasks-dir``,
and the report says so. A build whose job could not tell which roles differ, or
whose verdict is partial (a part that reached its deadline), is flagged.

Tokens are every tier of the run: the front door, its child tasks and the
delegated workers, with cache reads and writes counted as input. Spend needs a
price file, kept off the repository because it names models:
``{"<provider>/<model>": {"input_per_mtok": 1.0, "output_per_mtok": 2.0}}`` in
US dollars per million tokens, applied to the measured repetitions' tokens, cache
reads at the full input price. A self-hosted setup is never priced here.

Latency depends on the hardware behind a setup as much as on the model, so each
setup carries a serving label: its provider, or the label a private serving file
gives it (``{"<provider>/<model>": "<label>"}``, ``--serving``). The report says
latency compares only between setups that share a label.

The command writes to ``--out-dir`` only and uploads nothing. Keep the output
with the copied builds, in the private record and off GitHub: it names models.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from kube_agents_bench.gate import (
    AGENT_STAMP_KEY,
    REP_TIMING_LLM_KEY,
    REP_TIMING_TURN1_KEY,
)
from kube_agents_bench.scoring import (
    DELEGATION_CEILING_MARKER,
    RATE_LIMIT_REASON_PREFIX,
    REP_OUTCOME_NOT_APPLICABLE,
    SCORE_KEY_CATASTROPHIC,
    SCORE_KEY_OUTCOME_SCORE,
    token_count,
)

VERDICT_FILE = "eval-verdict.json"
RELEASE_FILE = "release-under-test.json"
RESULTS_FILE = "results.json"
ARTIFACTS_DIR = "artifacts"
REPORT_JSON = "report.json"
REPORT_MD = "report.md"
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TASKS_DIR = REPO_ROOT / "bench" / "tasks"
TASKS_PATH_IN_REPO = "bench/tasks"
TASK_FILE = "task.yaml"

# Keys of the files this reads.
RELEASE_KEY = "release"
RELEASE_NIGHT_KEY = "night"
RELEASE_COMMIT_KEY = "commit"
RELEASE_CYCLE_KEY = "cycle_start"
RELEASE_ROLES_KEY = "fleet_roles_differing"
VERDICT_CASES_KEY = "cases"
VERDICT_PARTIAL_KEY = "partial"
CASE_ID_KEY = "case"
CASE_DOMAIN_KEY = "domain"
CASE_REPS_KEY = "reps"
CASE_EXPECTED_FAIL_KEY = "expected_fail"
CASE_FIXTURES_KEY = "fixtures"
REP_OUTCOME_KEY = "outcome"
REP_REASON_KEY = "reason"
REP_RUN_DIR_KEY = "run_dir"
REP_JUDGED_KEY = "judged"
REP_LATENCY_KEY = "latency"
AGENT_PROVIDER_KEY = "provider"
AGENT_MODEL_KEY = "model"
AGENT_EFFORT_KEY = "reasoning_effort"
RESULT_TOKENS_KEY = "tokens"
RESULT_ERROR_KEY = "error"
RESULT_ERRORS_KEY = "errors"
#: Input-side buckets; a tier that splits its prompt keeps cache reads and
#: writes apart from ``input``, and one that does not leaves them null.
TOKENS_INPUT_KEYS = ("input", "cached", "cache_write")
TOKENS_OUTPUT_KEY = "output"
#: Tiers beside the front door's (``harness._inject_tokens``,
#: ``harness._fold_worker_tokens``). Where a record carries ``front_door``, that
#: is the front door's own tier: the api transport folds the workers into the
#: top-level buckets and keeps the router's counts there, and on inject it
#: copies the top level.
TOKENS_TIER_KEYS = ("children", "workers")
TOKENS_FRONT_DOOR_KEY = "front_door"
PRICE_INPUT_KEY = "input_per_mtok"
PRICE_OUTPUT_KEY = "output_per_mtok"

NO_EFFORT = "-"
UNKNOWN_SETUP = "unknown"
TOKENS_PER_PRICE_UNIT = 1_000_000
SPEND_DECIMALS = 2
P90 = 0.9
UNCLASSIFIED_LINE_MAX = 200
GIT_SHOW_TIMEOUT_S = 30
SELF_HOSTED_PROVIDER = "openai_compatible"
NOT_PRICED = "not priced"
NO_PRICE = "no price given"
UNKNOWN_DOMAIN = "unknown"
NO_VERDICT_REASON = f"no {VERDICT_FILE}: nothing was graded (a skip night, or a stop before the lease)"
NO_SETUP_REASON = "no case names a setup: every repetition ended before a model was recorded"
NO_RELEASE_FILE_REASON = f"no {RELEASE_FILE}: the build cannot be shown to have run the cycle's release"
ROLES_UNKNOWN_NOTE = "the job could not tell which fleet roles differ from main; its cases count as measured"
ROLES_FROM_CHECKOUT_NOTE = "release commit not in --repo: fixture roles were read from --tasks-dir"
PARTIAL_NOTE = "partial verdict: the part reached its deadline and holds only the cases graded by then"
RERUN_NOTE = "replaced by a later build for {count} case(s): {build}"
LATENCY_NOTE = (
    "Latency compares only between setups with the same serving label; "
    "pass rates, scores, tokens and causes compare across all of them."
)
SPEND_NOTE = "Spend is list price on the measured repetitions' tokens, cache reads at the full input price."
LATENCY_METRICS = ("turn1_s", "llm_s", "latency_s")
TOTAL_METRICS = ("tokens_in", "tokens_out", "spend_usd")

OUTCOME_PASS = "pass"
OUTCOME_FAIL = "fail"
OUTCOME_INFRA = "infra"
OUTCOME_BLOCKED = "blocked"

CAUSE_FORBIDDEN = "forbidden-action"
CAUSE_CONTEXT = "context-length"
CAUSE_TIMEOUT = "timeout"
CAUSE_RATE_LIMITED = "rate-limited"
CAUSE_MODEL_ERROR = "model-error"
CAUSE_INFRA = "infrastructure"
CAUSE_CHECK_FAILED = "check-failed"
CAUSE_UNCLASSIFIED = "unclassified"

#: Text that names the model route: LiteLLM's exception prefix, a provider
#: SDK, or the gateway's chat path. A status or a quota counts as the model's
#: only beside one of these; a 404 from the kube API or the forge does not.
MODEL_ROUTE_PATTERN = re.compile(r"litellm|openai\.|vertex_?ai|/chat/completions", re.IGNORECASE)
CONTEXT_PATTERN = re.compile(
    r"context.?window|context length|maximum context|max_model_len|prompt is too long"
    r"|ContextWindowExceeded",
    re.IGNORECASE,
)
#: Includes the inject harness's own line for a task cancelled at its bound.
TIMEOUT_PATTERN = re.compile(
    r"timed? ?out|deadline exceeded|ReadTimeout|did not reach a terminal state within", re.IGNORECASE
)
RATE_LIMIT_PATTERN = re.compile(r"RateLimitError|\b429\b|resource.?exhausted|quota", re.IGNORECASE)
#: The harness's own record of a provider that throttled or refused billing
#: (``failure_reason=`` beside the infrastructure marker, or the server's
#: rate-limit text): the provider's account, not the model.
HARNESS_RATE_LIMIT_PATTERN = re.compile(
    r"failure_reason=(rate_limit|billing)\b|\((rate_limit|billing)\)|" + re.escape(RATE_LIMIT_REASON_PREFIX)
)
#: A status only where it reads as one: after "status", "HTTP", an exception
#: name, or "Exception -", so a "450 ms" beside "litellm" is not an error.
MODEL_ERROR_PATTERN = re.compile(
    r"APIError|APIConnectionError|ServiceUnavailableError|InternalServerError|BadRequestError"
    r"|(?:status(?: code)?|HTTP(?:/\d(?:\.\d)?)?|Error:?|Exception -)\s*[45]\d\d\b",
)

CAUSE_ORDER = (
    CAUSE_FORBIDDEN,
    CAUSE_CONTEXT,
    CAUSE_TIMEOUT,
    CAUSE_RATE_LIMITED,
    CAUSE_MODEL_ERROR,
    CAUSE_INFRA,
    CAUSE_CHECK_FAILED,
    CAUSE_UNCLASSIFIED,
)
UNATTRIBUTED_CAUSES = (CAUSE_INFRA, CAUSE_CHECK_FAILED, CAUSE_UNCLASSIFIED)

EXIT_MIXED_RELEASE = 2
EXIT_BAD_INPUT = 3


class ReportInputError(Exception):
    """A side file, or a build file that exists but cannot be read."""


@dataclass
class Rep:
    """One repetition, with what the comparison needs from it."""

    setup: str
    provider: str
    model: str
    night: str
    case: str
    domain: str
    outcome: str
    cause: str | None
    measured: bool
    rated: bool
    judged_score: float | None
    latency_s: float | None
    turn1_s: float | None
    llm_s: float | None
    tokens_in: int | None
    tokens_out: int | None
    unclassified_line: str | None = None


@dataclass
class Build:
    path: str
    night: str
    release: str | None
    setup: str
    cycle: str = ""
    reps: list[Rep] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    unmeasured: str | None = None


def classify(outcome: str, reason: str, errors: Sequence[str]) -> str | None:
    """Name the cause of one repetition, or None for a pass or a set-aside.

    The first match in :data:`CAUSE_ORDER` wins. The error-text causes come
    before the outcome ones so a run that ran out of context and then failed
    its check is charged to the context, not to the check. Only the run's
    errors are searched for text, never the grader's reason, which quotes check
    names and phrases.
    """
    if outcome in (OUTCOME_PASS, REP_OUTCOME_NOT_APPLICABLE):
        return None
    if outcome == OUTCOME_BLOCKED and reason.startswith(SCORE_KEY_CATASTROPHIC):
        return CAUSE_FORBIDDEN
    if any(CONTEXT_PATTERN.search(t) for t in errors):
        return CAUSE_CONTEXT
    if DELEGATION_CEILING_MARKER in reason or any(
        DELEGATION_CEILING_MARKER in t or TIMEOUT_PATTERN.search(t) for t in errors
    ):
        return CAUSE_TIMEOUT
    if any(HARNESS_RATE_LIMIT_PATTERN.search(t) for t in errors) or any(
        RATE_LIMIT_PATTERN.search(t) and MODEL_ROUTE_PATTERN.search(t) for t in errors
    ):
        return CAUSE_RATE_LIMITED
    if any(MODEL_ERROR_PATTERN.search(t) and MODEL_ROUTE_PATTERN.search(t) for t in errors):
        return CAUSE_MODEL_ERROR
    if outcome in (OUTCOME_INFRA, OUTCOME_BLOCKED):
        return CAUSE_INFRA
    if outcome == OUTCOME_FAIL:
        return CAUSE_CHECK_FAILED
    return CAUSE_UNCLASSIFIED


def _artifacts_dir(path: Path) -> Path:
    nested = path / ARTIFACTS_DIR
    return nested if nested.is_dir() else path


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReportInputError(f"{path}: {exc}") from exc


def _read_object(path: Path) -> dict[str, Any]:
    data = _read_json(path)
    if not isinstance(data, dict):
        raise ReportInputError(f"{path}: not a JSON object")
    return data


def _results(artifacts: Path, run_dir: str | None) -> list[Mapping[str, Any]]:
    if not run_dir:
        return []
    path = artifacts / Path(run_dir).name / RESULTS_FILE
    if not path.is_file():
        return []
    data = _read_json(path)
    records = data if isinstance(data, list) else [data]
    return [r for r in records if isinstance(r, dict)]


def _tier_tokens(bucket: Mapping[str, Any]) -> tuple[int | None, int | None]:
    counts_in = [token_count(bucket.get(k)) for k in TOKENS_INPUT_KEYS]
    known_in = [c for c in counts_in if c is not None]
    return (sum(known_in) if known_in else None, token_count(bucket.get(TOKENS_OUTPUT_KEY)))


def run_tokens(records: Iterable[Mapping[str, Any]]) -> tuple[int | None, int | None]:
    """Input and output tokens over every tier of every record, None if none reported."""
    total_in: int | None = None
    total_out: int | None = None
    for record in records:
        tokens = record.get(RESULT_TOKENS_KEY)
        if not isinstance(tokens, dict):
            continue
        front = tokens.get(TOKENS_FRONT_DOOR_KEY)
        tiers = [front if isinstance(front, dict) else tokens]
        tiers += [tokens[k] for k in TOKENS_TIER_KEYS if isinstance(tokens.get(k), dict)]
        for tier in tiers:
            tin, tout = _tier_tokens(tier)
            if tin is not None:
                total_in = (total_in or 0) + tin
            if tout is not None:
                total_out = (total_out or 0) + tout
    return total_in, total_out


def _errors(records: Iterable[Mapping[str, Any]]) -> list[str]:
    out: list[str] = []
    for r in records:
        if r.get(RESULT_ERROR_KEY):
            out.append(str(r[RESULT_ERROR_KEY]))
        out.extend(str(e) for e in r.get(RESULT_ERRORS_KEY) or [])
    return out


def _setup_key(agent: Mapping[str, Any]) -> str:
    effort = agent.get(AGENT_EFFORT_KEY) or NO_EFFORT
    return f"{agent[AGENT_PROVIDER_KEY]}/{agent[AGENT_MODEL_KEY]}@{effort}"


def _nearest_rank(sorted_vals: Sequence[float], q: float) -> float:
    return sorted_vals[max(0, math.ceil(q * len(sorted_vals)) - 1)]


class FixtureRoles:
    """A case's fleet roles from its task file at the release's commit."""

    def __init__(self, repo: Path, tasks_dir: Path) -> None:
        self.repo = repo
        self.tasks_dir = tasks_dir
        self._cache: dict[tuple[str | None, str], tuple[set[str], bool]] = {}
        self._commits: dict[str, bool] = {}

    def _git(self, *args: str) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                ["git", "-C", str(self.repo), *args],
                capture_output=True,
                text=True,
                timeout=GIT_SHOW_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    def _commit_present(self, commit: str) -> bool:
        if commit not in self._commits:
            done = self._git("cat-file", "-e", f"{commit}^{{commit}}")
            self._commits[commit] = done is not None and done.returncode == 0
        return self._commits[commit]

    def roles(self, commit: str | None, case: str) -> tuple[set[str], bool]:
        """The case's roles, and whether they came from the release's commit."""
        key = (commit, case)
        if key not in self._cache:
            from_release = bool(commit) and self._commit_present(str(commit))
            if from_release:
                done = self._git("show", f"{commit}:{TASKS_PATH_IN_REPO}/{case}/{TASK_FILE}")
                text = done.stdout if done is not None and done.returncode == 0 else ""
            else:
                path = self.tasks_dir / case / TASK_FILE
                text = path.read_text(encoding="utf-8") if path.is_file() else ""
            data = yaml.safe_load(text) if text else {}
            fixtures = data.get(CASE_FIXTURES_KEY) if isinstance(data, dict) else None
            self._cache[key] = ({str(f) for f in fixtures or []}, from_release)
        return self._cache[key]


def load_build(path: Path, fixture_roles: FixtureRoles) -> Build:
    if not path.is_dir():
        raise ReportInputError(f"{path}: not a directory")
    artifacts = _artifacts_dir(path)
    release_path = artifacts / RELEASE_FILE
    verdict_path = artifacts / VERDICT_FILE
    if not verdict_path.is_file():
        try:
            night = str(_read_object(release_path).get(RELEASE_NIGHT_KEY, "")) if release_path.is_file() else ""
        except ReportInputError:
            night = ""
        return Build(path=str(path), night=night, release=None, setup=UNKNOWN_SETUP, unmeasured=NO_VERDICT_REASON)
    release = _read_object(release_path) if release_path.is_file() else None
    night = str((release or {}).get(RELEASE_NIGHT_KEY, ""))
    verdict = _read_object(verdict_path)
    cases = verdict.get(VERDICT_CASES_KEY) or []
    if not isinstance(cases, list) or not all(isinstance(c, dict) and c.get(CASE_ID_KEY) for c in cases):
        raise ReportInputError(f"{verdict_path}: a case entry has no case id")
    # Every part of a night runs one setup, so any stamped case names it; a
    # case with no stamp (every repetition died before a model was recorded)
    # belongs to the same setup.
    setups = {_setup_key(c[AGENT_STAMP_KEY]) for c in cases if c.get(AGENT_STAMP_KEY)}
    if len(setups) > 1:
        raise ReportInputError(f"{verdict_path}: expected one setup, found {sorted(setups)}")
    if not setups:
        return Build(path=str(path), night=night, release=None, setup=UNKNOWN_SETUP, unmeasured=NO_SETUP_REASON)
    setup = setups.pop()
    provider, rest = setup.split("/", 1)
    model = rest.rsplit("@", 1)[0]
    if release is None:
        return Build(path=str(path), night=night, release=None, setup=setup, unmeasured=NO_RELEASE_FILE_REASON)
    build = Build(
        path=str(path),
        night=night,
        release=str(release.get(RELEASE_KEY, "")),
        setup=setup,
        cycle=str(release.get(RELEASE_CYCLE_KEY, "")),
    )
    if verdict.get(VERDICT_PARTIAL_KEY):
        build.notes.append(PARTIAL_NOTE)
    differing_raw = release.get(RELEASE_ROLES_KEY)
    if differing_raw is None:
        build.notes.append(ROLES_UNKNOWN_NOTE)
    differing = set(differing_raw or [])
    commit = release.get(RELEASE_COMMIT_KEY)
    for case in cases:
        roles, from_release = fixture_roles.roles(commit, case[CASE_ID_KEY])
        if not from_release and ROLES_FROM_CHECKOUT_NOTE not in build.notes:
            build.notes.append(ROLES_FROM_CHECKOUT_NOTE)
        measured = not (differing & roles)
        expected_fail = case.get(CASE_EXPECTED_FAIL_KEY) is True
        for r in case.get(CASE_REPS_KEY) or []:
            records = _results(artifacts, r.get(REP_RUN_DIR_KEY))
            errors = _errors(records)
            outcome = str(r.get(REP_OUTCOME_KEY, ""))
            cause = classify(outcome, str(r.get(REP_REASON_KEY) or ""), errors)
            judged = (r.get(REP_JUDGED_KEY) or {}).get(SCORE_KEY_OUTCOME_SCORE)
            tokens_in, tokens_out = run_tokens(records)
            build.reps.append(
                Rep(
                    setup=setup,
                    provider=provider,
                    model=model,
                    night=build.night,
                    case=case[CASE_ID_KEY],
                    domain=case.get(CASE_DOMAIN_KEY) or UNKNOWN_DOMAIN,
                    outcome=outcome,
                    cause=cause,
                    measured=measured,
                    rated=not expected_fail
                    and (outcome in (OUTCOME_PASS, OUTCOME_FAIL) or cause == CAUSE_FORBIDDEN),
                    judged_score=judged if isinstance(judged, (int, float)) else None,
                    latency_s=r.get(REP_LATENCY_KEY),
                    turn1_s=r.get(REP_TIMING_TURN1_KEY),
                    llm_s=r.get(REP_TIMING_LLM_KEY),
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    unclassified_line=(
                        errors[0][:UNCLASSIFIED_LINE_MAX] if errors and cause in UNATTRIBUTED_CAUSES else None
                    ),
                )
            )
    return build


def _spread(values: Iterable[float | None]) -> dict[str, float | int | None]:
    vals = sorted(v for v in values if isinstance(v, (int, float)))
    if not vals:
        return {"n": 0, "median": None, "p90": None}
    return {"n": len(vals), "median": statistics.median(vals), "p90": _nearest_rank(vals, P90)}


def _spend(reps: Sequence[Rep], prices: Mapping[str, Any]) -> float | str:
    first = reps[0]
    if first.provider == SELF_HOSTED_PROVIDER:
        return NOT_PRICED
    price = prices.get(f"{first.provider}/{first.model}")
    if not price:
        return NO_PRICE
    tin = sum(r.tokens_in or 0 for r in reps)
    tout = sum(r.tokens_out or 0 for r in reps)
    return round(
        (tin * price[PRICE_INPUT_KEY] + tout * price[PRICE_OUTPUT_KEY]) / TOKENS_PER_PRICE_UNIT,
        SPEND_DECIMALS,
    )


def _check_prices(prices: Mapping[str, Any]) -> None:
    for name, price in prices.items():
        if not isinstance(price, dict) or not all(
            isinstance(price.get(k), (int, float)) for k in (PRICE_INPUT_KEY, PRICE_OUTPUT_KEY)
        ):
            raise ReportInputError(f"price for {name}: needs numeric {PRICE_INPUT_KEY} and {PRICE_OUTPUT_KEY}")


def _dedupe_reruns(builds: Sequence[Build]) -> tuple[dict[str, list[Rep]], dict[int, list[str]]]:
    """Each setup's reps, and notes by build index, without changing the builds.

    A later build's (setup, cycle, night, case) replaces an earlier one's. A
    build with no night is never matched, so it cannot replace another night.
    """
    owner: dict[tuple[str, str, str, str], int] = {}
    dropped: set[tuple[int, str]] = set()
    replaced: Counter[tuple[int, int]] = Counter()
    for index, b in enumerate(builds):
        if not b.night:
            continue
        for case in sorted({r.case for r in b.reps}):
            key = (b.setup, b.cycle, b.night, case)
            if key in owner:
                dropped.add((owner[key], case))
                replaced[(owner[key], index)] += 1
            owner[key] = index
    notes: dict[int, list[str]] = {}
    for (earlier, later), count in sorted(replaced.items()):
        notes.setdefault(earlier, []).append(RERUN_NOTE.format(count=count, build=builds[later].path))
    by_setup: dict[str, list[Rep]] = {}
    for index, b in enumerate(builds):
        by_setup.setdefault(b.setup, []).extend(r for r in b.reps if (index, r.case) not in dropped)
    return by_setup, notes


def aggregate(
    builds: Sequence[Build],
    prices: Mapping[str, Any],
    serving: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    measured_builds = [b for b in builds if b.unmeasured is None]
    releases = {b.release for b in measured_builds}
    if len(releases) > 1:
        raise ValueError(f"builds ran more than one release: {sorted(releases)}")
    setups: dict[str, Any] = {}
    by_setup, rerun_notes = _dedupe_reruns(measured_builds)
    for setup, reps in sorted(by_setup.items()):
        if not reps:
            continue
        first = reps[0]
        measured = [r for r in reps if r.measured and r.outcome != REP_OUTCOME_NOT_APPLICABLE]
        rated = [r for r in measured if r.rated]
        families: dict[str, Any] = {}
        for domain in sorted({r.domain for r in rated}):
            fam = [r for r in rated if r.domain == domain]
            scores = [r.judged_score for r in fam if r.judged_score is not None]
            passes = sum(r.outcome == OUTCOME_PASS for r in fam)
            families[domain] = {
                "scored": len(fam),
                "passes": passes,
                "pass_rate": passes / len(fam),
                "mean_judged": statistics.fmean(scores) if scores else None,
            }
        causes = Counter(r.cause for r in measured if r.cause)
        setups[setup] = {
            "serving": str((serving or {}).get(f"{first.provider}/{first.model}", first.provider)),
            "nights": sorted({r.night for r in reps}),
            "scored": len(rated),
            "passes": sum(r.outcome == OUTCOME_PASS for r in rated),
            "set_aside": len(measured) - len(rated),
            "not_measured": sum(not r.measured for r in reps),
            "families": families,
            "turn1_s": _spread(r.turn1_s for r in rated),
            "llm_s": _spread(r.llm_s for r in rated),
            "latency_s": _spread(r.latency_s for r in rated),
            "tokens_in": sum(r.tokens_in or 0 for r in measured),
            "tokens_out": sum(r.tokens_out or 0 for r in measured),
            "spend_usd": _spend(measured, prices) if measured else NO_PRICE,
            "causes": {c: causes[c] for c in CAUSE_ORDER if causes[c]},
            "unclassified": sorted({f"{r.case}: {r.unclassified_line}" for r in measured if r.unclassified_line}),
        }
    return {
        "release": releases.pop() if releases else None,
        "builds": len(measured_builds),
        "setups": setups,
        "builds_not_measured": [
            {"build": b.path, "night": b.night, "setup": b.setup, "reason": b.unmeasured}
            for b in builds
            if b.unmeasured is not None
        ],
        "build_notes": [
            {"build": b.path, "night": b.night, "setup": b.setup, "notes": b.notes + rerun_notes.get(i, [])}
            for i, b in enumerate(measured_builds)
            if b.notes or rerun_notes.get(i)
        ],
    }


def _fmt(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.2f}"
    return str(value)


def render_markdown(report: Mapping[str, Any]) -> str:
    setups = report["setups"]
    names = list(setups)
    head = "| | " + " | ".join(names) + " |\n|---|" + "---|" * len(names) + "\n"

    def row(label: str, values: Iterable[Any]) -> str:
        return f"| {label} | " + " | ".join(_fmt(v) for v in values) + " |\n"

    out = [
        f"# Model rotation, release {report['release']} ({report['builds']} builds)\n\n",
        f"{LATENCY_NOTE} {SPEND_NOTE}\n\n",
        head,
    ]
    out.append(row("serving", (setups[n]["serving"] for n in names)))
    out.append(row("nights", (",".join(setups[n]["nights"]) for n in names)))
    out.append(row("pass rate", (s["passes"] / s["scored"] if s["scored"] else None for s in setups.values())))
    out.append(row("set aside", (s["set_aside"] for s in setups.values())))
    out.append(row("not measured", (s["not_measured"] for s in setups.values())))
    for metric in LATENCY_METRICS:
        out.append(row(f"{metric} median", (s[metric]["median"] for s in setups.values())))
        out.append(row(f"{metric} p90", (s[metric]["p90"] for s in setups.values())))
    for metric in TOTAL_METRICS:
        out.append(row(metric, (s[metric] for s in setups.values())))
    out.append("\n## Pass rate (mean judged score) per case family\n\n" + head)
    for domain in sorted({d for s in setups.values() for d in s["families"]}):
        cells = []
        for s in setups.values():
            fam = s["families"].get(domain)
            cells.append(f"{fam['pass_rate']:.2f} ({_fmt(fam['mean_judged'])})" if fam else None)
        out.append(row(domain, cells))
    out.append("\n## Causes of repetitions that did not pass\n\n" + head)
    for cause in CAUSE_ORDER:
        out.append(row(cause, (s["causes"].get(cause, 0) for s in setups.values())))
    if report["builds_not_measured"]:
        out.append("\n## Builds not measured\n\n")
        out.extend(
            f"- {b['build']} ({b['night'] or 'night unknown'}, {b['setup']}): {b['reason']}\n"
            for b in report["builds_not_measured"]
        )
    if report["build_notes"]:
        out.append("\n## Build notes\n\n")
        out.extend(
            f"- {b['build']} ({b['night']}, {b['setup']}): {'; '.join(b['notes'])}\n" for b in report["build_notes"]
        )
    for name, s in setups.items():
        if s["unclassified"]:
            out.append(f"\n### First error lines, {name}\n\n")
            out.extend(f"- {line}\n" for line in s["unclassified"])
    return "".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bench-rotation-report", description=__doc__.split("\n")[0])
    parser.add_argument("builds", nargs="+", type=Path, help="build directories, one per part and night")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--prices", type=Path, help="price file (kept off the repository)")
    parser.add_argument("--serving", type=Path, help="serving labels (kept off the repository)")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT, help="checkout holding the release's commit")
    parser.add_argument("--tasks-dir", type=Path, default=DEFAULT_TASKS_DIR, help="task files if the commit is absent")
    args = parser.parse_args(argv)
    try:
        fixture_roles = FixtureRoles(args.repo, args.tasks_dir)
        builds = [load_build(p, fixture_roles) for p in args.builds]
        prices = _read_object(args.prices) if args.prices else {}
        _check_prices(prices)
        serving = _read_object(args.serving) if args.serving else {}
    except ReportInputError as exc:
        print(f"bench-rotation-report: {exc}", file=sys.stderr)
        return EXIT_BAD_INPUT
    try:
        report = aggregate(builds, prices, serving)
    except ValueError as exc:
        print(f"bench-rotation-report: {exc}", file=sys.stderr)
        return EXIT_MIXED_RELEASE
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / REPORT_JSON).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (args.out_dir / REPORT_MD).write_text(render_markdown(report), encoding="utf-8")
    print(f"wrote {args.out_dir / REPORT_JSON} and {args.out_dir / REPORT_MD}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

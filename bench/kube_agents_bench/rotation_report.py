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
well as models, and the command refuses. A build with no
``release-under-test.json`` cannot be shown to have run the cycle's release, so
it is listed as not measured, with its setup, and counted nowhere else.

Per setup it reports pass rate and mean judged outcome score per case family,
time to first reply, the seconds spent waiting on the model, wall clock, tokens,
list-price spend, and each failed repetition's cause. Only passed and failed
repetitions count toward a rate, as in ``bench-gate``; an infrastructure or
blocked one counts under its cause. A case that reads a fleet role the release's
fleet does not share with main is counted as not measured, as the roster doc
says. Its roles come from the case's task file at the release's commit, read
with ``git show`` in ``--repo``; when that commit is not there, from
``--tasks-dir``, and the report says so. A build whose job could not tell which
roles differ is flagged, and its cases count as measured.

Spend needs a price file, kept off the repository because it names models:
``{"<provider>/<model>": {"input_per_mtok": 1.0, "output_per_mtok": 2.0}}`` in
US dollars per million tokens, applied to the measured repetitions' tokens with
cache reads at the full input price. A self-hosted setup is never priced here.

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
import re
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from kube_agents_bench.scoring import (
    DELEGATION_CEILING_MARKER,
    RATE_LIMIT_REASON_PREFIX,
    SCORE_KEY_CATASTROPHIC,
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
RELEASE_ROLES_KEY = "fleet_roles_differing"
VERDICT_CASES_KEY = "cases"
CASE_ID_KEY = "case"
CASE_AGENT_KEY = "agent"
CASE_DOMAIN_KEY = "domain"
CASE_REPS_KEY = "reps"
CASE_FIXTURES_KEY = "fixtures"
AGENT_PROVIDER_KEY = "provider"
AGENT_MODEL_KEY = "model"
AGENT_EFFORT_KEY = "reasoning_effort"
RESULT_TOKENS_KEY = "tokens"
TOKENS_INPUT_KEY = "input"
TOKENS_OUTPUT_KEY = "output"
PRICE_INPUT_KEY = "input_per_mtok"
PRICE_OUTPUT_KEY = "output_per_mtok"
JUDGED_SCORE_KEY = "OutcomeScore"

NO_EFFORT = "-"
TOKENS_PER_PRICE_UNIT = 1_000_000
SPEND_DECIMALS = 2
P90 = 0.9
UNCLASSIFIED_LINE_MAX = 200
GIT_SHOW_TIMEOUT_S = 30
SELF_HOSTED_PROVIDER = "openai_compatible"
NOT_PRICED = "not priced"
NO_PRICE = "no price given"
UNKNOWN_DOMAIN = "unknown"
NO_RELEASE_FILE_REASON = f"no {RELEASE_FILE}: the build cannot be shown to have run the cycle's release"
ROLES_UNKNOWN_NOTE = "the job could not tell which fleet roles differ from main; its cases count as measured"
ROLES_FROM_CHECKOUT_NOTE = "release commit not in --repo: fixture roles were read from --tasks-dir"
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
OUTCOME_NOT_APPLICABLE = "not_applicable"
RATED_OUTCOMES = (OUTCOME_PASS, OUTCOME_FAIL)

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
MODEL_ROUTE_PATTERN = re.compile(
    r"litellm|openai\.|vertex_?ai|/chat/completions", re.IGNORECASE
)
CONTEXT_PATTERN = re.compile(
    r"context.?window|context length|maximum context|max_model_len|prompt is too long"
    r"|ContextWindowExceeded",
    re.IGNORECASE,
)
TIMEOUT_PATTERN = re.compile(r"timed? ?out|deadline exceeded|ReadTimeout", re.IGNORECASE)
RATE_LIMIT_PATTERN = re.compile(
    r"RateLimitError|\b429\b|resource.?exhausted|quota", re.IGNORECASE
)
#: The harness's own record of a provider that throttled or refused billing
#: (``failure_reason=`` beside the infrastructure marker, or the server's
#: rate-limit text): the provider's account, not the model.
HARNESS_RATE_LIMIT_PATTERN = re.compile(
    r"failure_reason=(rate_limit|billing)\b|\((rate_limit|billing)\)"
    + "|" + re.escape(RATE_LIMIT_REASON_PREFIX)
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

EXIT_MIXED_RELEASE = 2
EXIT_BAD_INPUT = 3


class ReportInputError(Exception):
    """A build directory or a side file the report cannot read."""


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
    reps: list[Rep] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def classify(outcome: str, reason: str, errors: Sequence[str]) -> str | None:
    """Name the cause of one repetition, or None for a pass or a set-aside.

    The first match in :data:`CAUSE_ORDER` wins. The error-text causes come
    before the outcome ones so a run that ran out of context and then failed
    its check is charged to the context, not to the check. Only the run's
    errors are searched for text, never the grader's reason, which quotes check
    names and phrases.
    """
    if outcome in (OUTCOME_PASS, OUTCOME_NOT_APPLICABLE):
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
    return nested if (nested / VERDICT_FILE).is_file() else path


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


def _tokens(records: Iterable[Mapping[str, Any]], key: str) -> int | None:
    counts = [token_count((r.get(RESULT_TOKENS_KEY) or {}).get(key)) for r in records]
    known = [c for c in counts if c is not None]
    return sum(known) if known else None


def _errors(records: Iterable[Mapping[str, Any]]) -> list[str]:
    out: list[str] = []
    for r in records:
        if r.get("error"):
            out.append(str(r["error"]))
        out.extend(str(e) for e in r.get("errors") or [])
    return out


def _setup_key(agent: Mapping[str, Any]) -> str:
    effort = agent.get(AGENT_EFFORT_KEY) or NO_EFFORT
    return f"{agent[AGENT_PROVIDER_KEY]}/{agent[AGENT_MODEL_KEY]}@{effort}"


class FixtureRoles:
    """A case's fleet roles from its task file at the release's commit."""

    def __init__(self, repo: Path, tasks_dir: Path) -> None:
        self.repo = repo
        self.tasks_dir = tasks_dir
        self._cache: dict[tuple[str | None, str], tuple[set[str], bool]] = {}

    def _git_show(self, commit: str, case: str) -> str | None:
        try:
            done = subprocess.run(
                ["git", "-C", str(self.repo), "show", f"{commit}:{TASKS_PATH_IN_REPO}/{case}/{TASK_FILE}"],
                capture_output=True,
                text=True,
                timeout=GIT_SHOW_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return done.stdout if done.returncode == 0 else None

    def _commit_present(self, commit: str) -> bool:
        try:
            done = subprocess.run(
                ["git", "-C", str(self.repo), "cat-file", "-e", f"{commit}^{{commit}}"],
                capture_output=True,
                timeout=GIT_SHOW_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return done.returncode == 0

    def roles(self, commit: str | None, case: str) -> tuple[set[str], bool]:
        """The case's roles, and whether they came from the release's commit."""
        key = (commit, case)
        if key not in self._cache:
            text: str | None = None
            from_release = bool(commit) and self._commit_present(commit)
            if from_release:
                text = self._git_show(commit, case) or ""
            else:
                path = self.tasks_dir / case / TASK_FILE
                text = path.read_text(encoding="utf-8") if path.is_file() else ""
            data = yaml.safe_load(text) if text else {}
            fixtures = data.get(CASE_FIXTURES_KEY) if isinstance(data, dict) else None
            self._cache[key] = ({str(f) for f in fixtures or []}, from_release)
        return self._cache[key]


def load_build(path: Path, fixture_roles: FixtureRoles) -> Build:
    artifacts = _artifacts_dir(path)
    verdict = _read_object(artifacts / VERDICT_FILE)
    cases = verdict.get(VERDICT_CASES_KEY) or []
    if not isinstance(cases, list) or not all(isinstance(c, dict) and c.get(CASE_ID_KEY) for c in cases):
        raise ReportInputError(f"{artifacts / VERDICT_FILE}: a case entry has no case id")
    # Every part of a night runs one setup, so any stamped case names it; a
    # case with no stamp (every repetition died before a model was recorded)
    # belongs to the same setup.
    setups = {_setup_key(c[CASE_AGENT_KEY]) for c in cases if c.get(CASE_AGENT_KEY)}
    if len(setups) != 1:
        raise ReportInputError(
            f"{artifacts / VERDICT_FILE}: expected one setup, found {sorted(setups) or 'none'}"
        )
    setup = setups.pop()
    provider, rest = setup.split("/", 1)
    model = rest.rsplit("@", 1)[0]
    release_path = artifacts / RELEASE_FILE
    if not release_path.is_file():
        return Build(path=str(path), night="", release=None, setup=setup, notes=[NO_RELEASE_FILE_REASON])
    release = _read_object(release_path)
    build = Build(
        path=str(path),
        night=str(release.get(RELEASE_NIGHT_KEY, "")),
        release=str(release.get(RELEASE_KEY, "")),
        setup=setup,
    )
    differing_raw = release.get(RELEASE_ROLES_KEY)
    if differing_raw is None:
        build.notes.append(ROLES_UNKNOWN_NOTE)
    differing = set(differing_raw or [])
    commit = release.get(RELEASE_COMMIT_KEY)
    for case in cases:
        roles, from_release = fixture_roles.roles(commit, case[CASE_ID_KEY])
        if differing and not from_release and ROLES_FROM_CHECKOUT_NOTE not in build.notes:
            build.notes.append(ROLES_FROM_CHECKOUT_NOTE)
        measured = not (differing & roles)
        for r in case.get(CASE_REPS_KEY) or []:
            records = _results(artifacts, r.get("run_dir"))
            errors = _errors(records)
            outcome = str(r.get("outcome", ""))
            cause = classify(outcome, str(r.get("reason") or ""), errors)
            judged = (r.get("judged") or {}).get(JUDGED_SCORE_KEY)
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
                    judged_score=judged if isinstance(judged, (int, float)) else None,
                    latency_s=r.get("latency"),
                    turn1_s=r.get("turn1_s"),
                    llm_s=r.get("llm_s"),
                    tokens_in=_tokens(records, TOKENS_INPUT_KEY),
                    tokens_out=_tokens(records, TOKENS_OUTPUT_KEY),
                    unclassified_line=(
                        errors[0][:UNCLASSIFIED_LINE_MAX]
                        if errors and cause in (CAUSE_INFRA, CAUSE_CHECK_FAILED, CAUSE_UNCLASSIFIED)
                        else None
                    ),
                )
            )
    return build


def _spread(values: Iterable[float | None]) -> dict[str, float | int | None]:
    vals = sorted(v for v in values if isinstance(v, (int, float)))
    if not vals:
        return {"n": 0, "median": None, "p90": None}
    p90 = vals[min(len(vals) - 1, int(P90 * len(vals)))]
    return {"n": len(vals), "median": statistics.median(vals), "p90": p90}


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


def aggregate(
    builds: Sequence[Build],
    prices: Mapping[str, Any],
    serving: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    measured_builds = [b for b in builds if b.release is not None]
    releases = {b.release for b in measured_builds}
    if len(releases) > 1:
        raise ValueError(f"builds ran more than one release: {sorted(releases)}")
    by_setup: dict[str, list[Rep]] = defaultdict(list)
    for b in measured_builds:
        by_setup[b.setup].extend(b.reps)
    setups: dict[str, Any] = {}
    for setup, reps in sorted(by_setup.items()):
        if not reps:
            continue
        first = reps[0]
        measured = [r for r in reps if r.measured and r.outcome != OUTCOME_NOT_APPLICABLE]
        rated = [r for r in measured if r.outcome in RATED_OUTCOMES]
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
            "unclassified": sorted(
                {f"{r.case}: {r.unclassified_line}" for r in measured if r.unclassified_line}
            ),
        }
    return {
        "release": releases.pop() if releases else None,
        "builds": len(measured_builds),
        "setups": setups,
        "builds_not_measured": [
            {"build": b.path, "setup": b.setup, "reason": "; ".join(b.notes)}
            for b in builds
            if b.release is None
        ],
        "build_notes": [
            {"build": b.path, "night": b.night, "setup": b.setup, "notes": b.notes}
            for b in measured_builds
            if b.notes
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
    out.append(row("set aside (infra, blocked)", (s["set_aside"] for s in setups.values())))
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
    out.append("\n## Failures by cause\n\n" + head)
    for cause in CAUSE_ORDER:
        out.append(row(cause, (s["causes"].get(cause, 0) for s in setups.values())))
    if report["builds_not_measured"]:
        out.append("\n## Builds not measured\n\n")
        out.extend(f"- {b['build']} ({b['setup']}): {b['reason']}\n" for b in report["builds_not_measured"])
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

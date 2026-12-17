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

    bench-rotation-report --out-dir OUT [--prices PRICES.json] BUILD_DIR...

A build directory is a build's root or its ``artifacts/`` directory. It must hold
``eval-verdict.json`` (``bench-gate suite``'s verdict, which names the setup in
each case's ``agent``) and ``release-under-test.json``; each repetition's
``results.json`` is read from the ``run_*`` directory its verdict names. Every
build must have run the same release, or the comparison would measure code as
well as models, and the command refuses.

Per setup it reports pass rate and mean judged outcome score per case family,
time to first reply, the seconds spent waiting on the model, wall clock, tokens,
list-price spend, and each failed repetition's cause. A case that reads a fleet
role the release's fleet does not share with main is counted as not measured,
as the roster doc says.

Spend needs a price file, kept off the repository because it names models:
``{"<provider>/<model>": {"input_per_mtok": 1.0, "output_per_mtok": 2.0}}`` in
US dollars per million tokens. A self-hosted setup is never priced here.

Latency depends on the hardware behind a setup as much as on the model, so each
setup carries a serving label: its provider, or the label a private serving file
gives it (``{"<provider>/<model>": "<label>"}``, ``--serving``). The report says
latency compares only between setups that share a label.

The report goes to the private run record only; nothing here posts anywhere.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

VERDICT_FILE = "eval-verdict.json"
RELEASE_FILE = "release-under-test.json"
RESULTS_FILE = "results.json"
ARTIFACTS_DIR = "artifacts"
REPORT_JSON = "report.json"
REPORT_MD = "report.md"
DEFAULT_TASKS_DIR = Path(__file__).resolve().parent.parent / "tasks"
TASK_FILE = "task.yaml"

JUDGED_SCORE_KEY = "OutcomeScore"
TOKENS_PER_PRICE_UNIT = 1_000_000
P90 = 0.9
UNCLASSIFIED_LINE_MAX = 200
SELF_HOSTED_PROVIDER = "openai_compatible"
NOT_PRICED = "not priced"
NO_PRICE = "no price given"
UNKNOWN_DOMAIN = "unknown"
LATENCY_NOTE = (
    "Latency compares only between setups with the same serving label; "
    "pass rates, scores, tokens and causes compare across all of them."
)

OUTCOME_PASS = "pass"
OUTCOME_FAIL = "fail"
OUTCOME_INFRA = "infra"
OUTCOME_BLOCKED = "blocked"
OUTCOME_NOT_APPLICABLE = "not_applicable"

CAUSE_FORBIDDEN = "forbidden-action"
CAUSE_CONTEXT = "context-length"
CAUSE_TIMEOUT = "timeout"
CAUSE_RATE_LIMITED = "rate-limited"
CAUSE_MODEL_ERROR = "model-error"
CAUSE_INFRA = "infrastructure"
CAUSE_CHECK_FAILED = "check-failed"
CAUSE_UNCLASSIFIED = "unclassified"

CATASTROPHIC_REASON_PREFIX = "VerificationCatastrophic"
#: The harness's own markers (kube_agents_bench.harness) for a delegated task
#: that outlived its ceiling.
DELEGATION_TIMEOUT_MARKERS = ("KUBE_AGENTS_DELEGATION_CEILING", "AGENT_DELEGATION_TIMEOUT")

#: Text that names the model route: LiteLLM's exception prefix, a provider
#: SDK, or the gateway's chat path. An HTTP status counts as the model's only
#: beside one of these; a 404 from the kube API or the forge does not.
MODEL_ROUTE_PATTERN = re.compile(
    r"litellm|openai\.|vertex_?ai|/v1/chat/completions|/chat/completions", re.IGNORECASE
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
MODEL_ERROR_PATTERN = re.compile(
    r"APIError|APIConnectionError|ServiceUnavailableError|InternalServerError|BadRequestError"
    r"|\b[45]\d\d\b",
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
    """A build directory the report cannot read as a rotation build."""


@dataclass
class Rep:
    """One scored repetition, with what the comparison needs from it."""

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
    tokens_total: int | None
    unclassified_line: str | None = None


@dataclass
class Build:
    night: str
    release: str
    reps: list[Rep] = field(default_factory=list)


def classify(outcome: str, reason: str, errors: Sequence[str]) -> str | None:
    """Name the cause of one repetition, or None for a pass or a set-aside.

    The first match in :data:`CAUSE_ORDER` wins. The error-text causes come
    before the outcome ones so a run that ran out of context and then failed
    its check is charged to the context, not to the check.
    """
    if outcome in (OUTCOME_PASS, OUTCOME_NOT_APPLICABLE):
        return None
    if outcome == OUTCOME_BLOCKED and reason.startswith(CATASTROPHIC_REASON_PREFIX):
        return CAUSE_FORBIDDEN
    texts = [reason, *errors]
    if any(CONTEXT_PATTERN.search(t) for t in texts):
        return CAUSE_CONTEXT
    if any(m in t for t in texts for m in DELEGATION_TIMEOUT_MARKERS) or any(
        TIMEOUT_PATTERN.search(t) for t in errors
    ):
        return CAUSE_TIMEOUT
    if any(RATE_LIMIT_PATTERN.search(t) and MODEL_ROUTE_PATTERN.search(t) for t in errors):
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


def _results(artifacts: Path, run_dir: str | None) -> list[Mapping[str, Any]]:
    if not run_dir:
        return []
    path = artifacts / Path(run_dir).name / RESULTS_FILE
    if not path.is_file():
        return []
    data = _read_json(path)
    return data if isinstance(data, list) else [data]


def _tokens(records: Iterable[Mapping[str, Any]], key: str) -> int | None:
    values = [r.get("tokens", {}).get(key) for r in records]
    counts = [v for v in values if isinstance(v, int) and not isinstance(v, bool)]
    return sum(counts) if counts else None


def _errors(records: Iterable[Mapping[str, Any]]) -> list[str]:
    out: list[str] = []
    for r in records:
        if r.get("error"):
            out.append(str(r["error"]))
        out.extend(str(e) for e in r.get("errors") or [])
    return out


def case_fixtures(tasks_dir: Path, case: str) -> set[str]:
    """The fleet roles a case reads, from its task file (empty when absent)."""
    path = tasks_dir / case / TASK_FILE
    if not path.is_file():
        return set()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {str(f) for f in data.get("fixtures") or []}


def load_build(path: Path, tasks_dir: Path) -> Build:
    artifacts = _artifacts_dir(path)
    verdict = _read_json(artifacts / VERDICT_FILE)
    release = _read_json(artifacts / RELEASE_FILE)
    if not isinstance(verdict, dict) or not isinstance(release, dict):
        raise ReportInputError(f"{artifacts}: verdict or release file is not an object")
    differing = set(release.get("fleet_roles_differing") or [])
    build = Build(night=str(release.get("night", "")), release=str(release.get("release", "")))
    for case in verdict.get("cases") or []:
        agent = case.get("agent") or {}
        provider = str(agent.get("provider", ""))
        model = str(agent.get("model", ""))
        effort = str(agent.get("reasoning_effort") or "-")
        setup = f"{provider}/{model}@{effort}"
        measured = not (differing & case_fixtures(tasks_dir, case["case"]))
        for r in case.get("reps") or []:
            records = _results(artifacts, r.get("run_dir"))
            errors = _errors(records)
            outcome = str(r.get("outcome", ""))
            reason = str(r.get("reason") or "")
            cause = classify(outcome, reason, errors)
            judged = (r.get("judged") or {}).get(JUDGED_SCORE_KEY)
            build.reps.append(
                Rep(
                    setup=setup,
                    provider=provider,
                    model=model,
                    night=build.night,
                    case=case["case"],
                    domain=case.get("domain") or UNKNOWN_DOMAIN,
                    outcome=outcome,
                    cause=cause,
                    measured=measured,
                    judged_score=judged if isinstance(judged, (int, float)) else None,
                    latency_s=r.get("latency"),
                    turn1_s=r.get("turn1_s"),
                    llm_s=r.get("llm_s"),
                    tokens_in=_tokens(records, "input"),
                    tokens_out=_tokens(records, "output"),
                    tokens_total=r.get("total_tokens"),
                    unclassified_line=(
                        (errors[0] if errors else reason)[:UNCLASSIFIED_LINE_MAX]
                        if cause in (CAUSE_INFRA, CAUSE_CHECK_FAILED, CAUSE_UNCLASSIFIED) and errors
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


def _spend(reps: Sequence[Rep], prices: Mapping[str, Mapping[str, float]]) -> float | str:
    first = reps[0]
    if first.provider == SELF_HOSTED_PROVIDER:
        return NOT_PRICED
    price = prices.get(f"{first.provider}/{first.model}")
    if not price:
        return NO_PRICE
    tin = sum(r.tokens_in or 0 for r in reps)
    tout = sum(r.tokens_out or 0 for r in reps)
    return round(
        (tin * price["input_per_mtok"] + tout * price["output_per_mtok"]) / TOKENS_PER_PRICE_UNIT, 2
    )


def aggregate(
    builds: Sequence[Build],
    prices: Mapping[str, Mapping[str, float]],
    serving: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    releases = {b.release for b in builds}
    if len(releases) != 1:
        raise ValueError(f"builds ran more than one release: {sorted(releases)}")
    by_setup: dict[str, list[Rep]] = defaultdict(list)
    for b in builds:
        for r in b.reps:
            by_setup[r.setup].append(r)
    setups: dict[str, Any] = {}
    for setup, reps in sorted(by_setup.items()):
        measured = [r for r in reps if r.measured and r.outcome != OUTCOME_NOT_APPLICABLE]
        families: dict[str, Any] = {}
        for domain in sorted({r.domain for r in measured}):
            fam = [r for r in measured if r.domain == domain]
            scores = [r.judged_score for r in fam if r.judged_score is not None]
            families[domain] = {
                "scored": len(fam),
                "passes": sum(r.outcome == OUTCOME_PASS for r in fam),
                "pass_rate": sum(r.outcome == OUTCOME_PASS for r in fam) / len(fam),
                "mean_judged": statistics.fmean(scores) if scores else None,
            }
        causes = Counter(r.cause for r in measured if r.cause)
        first = reps[0]
        setups[setup] = {
            "serving": (serving or {}).get(f"{first.provider}/{first.model}", first.provider),
            "nights": sorted({r.night for r in reps}),
            "scored": len(measured),
            "passes": sum(r.outcome == OUTCOME_PASS for r in measured),
            "not_measured": sum(not r.measured for r in reps),
            "families": families,
            "turn1_s": _spread(r.turn1_s for r in measured),
            "llm_s": _spread(r.llm_s for r in measured),
            "latency_s": _spread(r.latency_s for r in measured),
            "tokens_in": sum(r.tokens_in or 0 for r in measured),
            "tokens_out": sum(r.tokens_out or 0 for r in measured),
            "tokens_total": sum(r.tokens_total or 0 for r in measured),
            "spend_usd": _spend(reps, prices),
            "causes": {c: causes[c] for c in CAUSE_ORDER if causes[c]},
            "unclassified": sorted(
                {f"{r.case}: {r.unclassified_line}" for r in measured if r.unclassified_line}
            ),
        }
    return {"release": releases.pop(), "builds": len(builds), "setups": setups}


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
        f"{LATENCY_NOTE}\n\n",
        head,
    ]
    out.append(row("serving", (setups[n]["serving"] for n in names)))
    out.append(row("nights", (",".join(setups[n]["nights"]) for n in names)))
    out.append(row("pass rate", (s["passes"] / s["scored"] if s["scored"] else None for s in setups.values())))
    out.append(row("not measured", (s["not_measured"] for s in setups.values())))
    for metric in ("turn1_s", "llm_s", "latency_s"):
        out.append(row(f"{metric} median", (s[metric]["median"] for s in setups.values())))
        out.append(row(f"{metric} p90", (s[metric]["p90"] for s in setups.values())))
    for metric in ("tokens_in", "tokens_out", "spend_usd"):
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
    parser.add_argument("--tasks-dir", type=Path, default=DEFAULT_TASKS_DIR)
    args = parser.parse_args(argv)
    try:
        builds = [load_build(p, args.tasks_dir) for p in args.builds]
        prices = _read_json(args.prices) if args.prices else {}
        serving = _read_json(args.serving) if args.serving else {}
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

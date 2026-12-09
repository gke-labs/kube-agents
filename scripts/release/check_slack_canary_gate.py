#!/usr/bin/env python3
"""Release gate: require the real-Slack nightly canary green on its last N UTC nights.

Checks the GCS archive of ``ci-kube-agents-eval-nightly-slack`` (the 3-case
real-Slack canary run nightly by Prow). Because ``hack/slack-lane/run.sh``
always exits 0 so Prow records every case, ``finished.json`` alone is not
enough: a run counts as green only when ``finished.json`` reports
``passed: true`` AND ``artifacts/slack-lane/summary.jsonl`` contains every
expected case from ``hack/slack-lane/cases.txt`` with integer ``exit == 0``,
boolean ``passed: true`` (written by ``hack/slack-lane/grade.py`` from the
case's ``results.json`` verification report), and every ``then:`` case
reporting ``timing.slack_then_outcome == "settled"``.

Builds are grouped by UTC calendar date (using ``finished.json``'s timestamp)
and only the newest finished build per UTC date is evaluated, so a later green
rerun on the same UTC date supersedes an earlier red build for that date while
multiple reruns on one day still count as a single night and cannot wash out an
earlier red night. Only the single newest build may be skipped when
``finished.json`` is missing (still in flight). Any older build without
``finished.json`` is treated as an incomplete/crashed run and fails the gate.
The newest finished build must be fresher than ``--max-stale-hours`` (default
48h) and the oldest build in the N-night window must be fresher than
``max_stale_hours + (required_nights - 1) * 24h`` (default 96h) so a stopped
cron or multi-night gap cannot pass on old builds.

Fails closed (exits non-zero) on fewer than ``--required-nights`` distinct UTC
nights of finished builds, a stale newest build, any non-green night in the
window, or a GCS read error.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import pathlib
import subprocess
import sys
import time
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from eval_dashboard.collect import SLACK_LANE_PREFIX  # noqa: E402
from poll_rc_eval_verdict import (  # noqa: E402
    _NOT_FOUND_PATTERNS,
    build_dirs,
    build_url,
)

DEFAULT_LOGS_PREFIX = SLACK_LANE_PREFIX
DEFAULT_CASES_FILE = REPO_ROOT / "hack" / "slack-lane" / "cases.txt"
DEFAULT_REQUIRED_NIGHTS = 3
DEFAULT_MAX_STALE_HOURS = 48.0
GCLOUD_TIMEOUT_SECONDS = 60
SECONDS_PER_HOUR = 3600.0


def _build_url(gcs_base: str) -> str:
    return build_url(gcs_base) or gcs_base


def _is_valid_timestamp(ts: Any) -> bool:
    """Return True iff ``ts`` is a finite int/float convertible to UTC datetime."""
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or not math.isfinite(ts):
        return False
    try:
        datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    except (OverflowError, OSError, ValueError):
        return False
    return True


def _cell(value: str) -> str:
    """Escape a value for a Markdown table cell."""
    return (
        value.replace("\r", " ")
        .replace("\n", " ")
        .replace("|", "\\|")
        .replace("`", "'")
    )


def load_expected_cases(cases_file: pathlib.Path) -> dict[str, bool]:
    """Parse ``hack/slack-lane/cases.txt`` into ``{case_id: has_then}``.

    Mirrors ``hack/slack-lane/run.sh``: split on ``" then: "`` only when no
    ``#`` appears before it, strip ``#`` comments from the case side, remove
    all whitespace from the case id, and set ``has_then`` only when the reply
    is non-empty.
    """
    expected: dict[str, bool] = {}
    for raw in cases_file.read_text(encoding="utf-8").splitlines():
        line = raw
        reply = ""
        if " then: " in line:
            before, after = line.split(" then: ", 1)
            if "#" not in before:
                reply = after
                line = before
        line = line.split("#", 1)[0]
        case_id = "".join(line.split())
        if not case_id:
            continue
        expected[case_id] = bool(reply)
    if not expected:
        raise ValueError(f"no cases found in {cases_file}")
    return expected


def _run_gcloud(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gcloud", *args],
        capture_output=True,
        text=True,
        timeout=GCLOUD_TIMEOUT_SECONDS,
        check=False,
    )


def _list_build_dirs(logs_prefix: str) -> list[str]:
    prefix = logs_prefix.rstrip("/") + "/"
    proc = _run_gcloud(["storage", "ls", prefix])
    if proc.returncode != 0:
        raise RuntimeError(
            f"gcloud storage ls {prefix} failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )
    return [url for _, url in build_dirs(proc.stdout)]


def _read_gcs_object(uri: str) -> str | None:
    """Read a GCS object. Returns None only on NotFound; raises on other errors."""
    proc = _run_gcloud(["storage", "cat", uri])
    if proc.returncode == 0:
        return proc.stdout
    stderr_lower = proc.stderr.lower()
    if any(pattern in stderr_lower for pattern in _NOT_FOUND_PATTERNS):
        return None
    raise RuntimeError(
        f"gcloud storage cat {uri} failed (exit {proc.returncode}): {proc.stderr.strip()}"
    )


def _fail_verdict(
    build_id: str,
    base: str,
    ts: Any,
    reason: str,
    cases: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "build_id": build_id,
        "gcs_base": base,
        "url": _build_url(base),
        "timestamp": ts if _is_valid_timestamp(ts) else None,
        "passed": False,
        "reason": reason,
        "cases": cases or [],
    }


def evaluate_build(
    gcs_base: str,
    expected_cases: dict[str, bool],
    allow_in_flight: bool = False,
) -> dict[str, Any] | None:
    """Inspect one build directory.

    Returns ``None`` only when ``allow_in_flight`` is True and ``finished.json``
    does not exist yet.
    """
    base = gcs_base.rstrip("/") + "/"
    build_id = base.rstrip("/").rsplit("/", 1)[-1]
    finished_raw = _read_gcs_object(f"{base}finished.json")
    if finished_raw is None:
        if allow_in_flight:
            return None
        return _fail_verdict(
            build_id, base, None, "missing finished.json on non-newest build (crashed or evicted)"
        )

    try:
        finished = json.loads(finished_raw)
    except json.JSONDecodeError as exc:
        return _fail_verdict(build_id, base, None, f"malformed finished.json: {exc}")

    if not isinstance(finished, dict):
        return _fail_verdict(build_id, base, None, "finished.json is not a JSON object")

    ts = finished.get("timestamp")
    if finished.get("passed") is not True:
        return _fail_verdict(
            build_id,
            base,
            ts,
            f"finished.json passed={finished.get('passed')!r} result={finished.get('result')!r}",
        )
    if not _is_valid_timestamp(ts):
        return _fail_verdict(
            build_id,
            base,
            None,
            f"finished.json has missing or invalid timestamp={ts!r}",
        )

    summary_raw = _read_gcs_object(f"{base}artifacts/slack-lane/summary.jsonl")
    if summary_raw is None:
        return _fail_verdict(
            build_id,
            base,
            ts,
            "missing artifacts/slack-lane/summary.jsonl (lane skipped or crashed)",
        )

    rows: list[dict[str, Any]] = []
    for line in summary_raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            return _fail_verdict(build_id, base, ts, f"malformed summary.jsonl: {exc}")
        if not isinstance(parsed, dict):
            return _fail_verdict(build_id, base, ts, "non-object line in summary.jsonl")
        rows.append(parsed)

    if not rows:
        return _fail_verdict(build_id, base, ts, "empty artifacts/slack-lane/summary.jsonl")

    seen: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    for row in rows:
        case_name = str(row.get("case") or "<unknown>")
        seen[case_name] = row
        exit_code = row.get("exit")
        if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code != 0:
            failures.append(f"{case_name} (exit={exit_code!r})")
            continue
        case_passed = row.get("passed")
        if case_passed is not True:
            detail = f"passed={case_passed!r}"
            failed_checks = row.get("failed_checks")
            if isinstance(failed_checks, list) and failed_checks:
                detail += " failed_checks=" + ",".join(str(c) for c in failed_checks)
            elif row.get("error"):
                detail += f" error={row.get('error')}"
            failures.append(f"{case_name} ({detail})")
            continue
        timing = row.get("timing")
        if timing is not None and not isinstance(timing, dict):
            failures.append(f"{case_name} (malformed timing)")
            continue
        then_outcome = timing.get("slack_then_outcome") if isinstance(timing, dict) else None
        if expected_cases.get(case_name):
            if then_outcome != "settled":
                failures.append(f"{case_name} (then={then_outcome!r})")
        elif then_outcome is not None and then_outcome != "settled":
            failures.append(f"{case_name} (then={then_outcome!r})")

    missing = [c for c in expected_cases if c not in seen]
    if missing:
        failures.append("missing cases: " + ", ".join(missing))

    if failures:
        return _fail_verdict(
            build_id, base, ts, "failed: " + "; ".join(failures), cases=rows
        )

    return {
        "build_id": build_id,
        "gcs_base": base,
        "url": _build_url(base),
        "timestamp": ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None,
        "passed": True,
        "reason": f"{len(expected_cases)}/{len(expected_cases)} cases green",
        "cases": rows,
    }


def _utc_night_key(verdict: dict[str, Any]) -> tuple[str, str]:
    """Return a deduplication key for a verdict's UTC calendar date.

    Builds without a valid numeric timestamp (e.g. crashed/corrupt builds) get
    a unique key so they are never collapsed into another build.
    """
    ts = verdict.get("timestamp")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        try:
            day = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%d")
            return ("date", day)
        except (OverflowError, OSError, ValueError):
            pass
    return ("unknown", str(verdict.get("build_id") or ""))


def check_gate(
    logs_prefix: str = DEFAULT_LOGS_PREFIX,
    required_nights: int = DEFAULT_REQUIRED_NIGHTS,
    max_stale_hours: float = DEFAULT_MAX_STALE_HOURS,
    cases_file: pathlib.Path = DEFAULT_CASES_FILE,
    now_ts: float | None = None,
) -> tuple[bool, str, list[dict[str, Any]]]:
    """Evaluate the last ``required_nights`` distinct UTC nights of finished canary builds."""
    if required_nights < 1:
        raise ValueError("required_nights must be >= 1")
    expected_cases = load_expected_cases(cases_file)
    now = time.time() if now_ts is None else now_ts

    dirs = _list_build_dirs(logs_prefix)
    results: list[dict[str, Any]] = []
    seen_nights: set[tuple[str, str]] = set()
    for idx, gcs_base in enumerate(dirs):
        verdict = evaluate_build(
            gcs_base, expected_cases=expected_cases, allow_in_flight=(idx == 0)
        )
        if verdict is None:
            continue
        night_key = _utc_night_key(verdict)
        if night_key in seen_nights:
            continue
        seen_nights.add(night_key)
        results.append(verdict)
        if len(results) >= required_nights:
            break

    if len(results) < required_nights:
        return (
            False,
            f"only {len(results)} distinct UTC night(s) of finished Slack canary builds found; {required_nights} required",
            results,
        )

    newest_ts = results[0].get("timestamp")
    if not _is_valid_timestamp(newest_ts):
        return (
            False,
            f"newest finished build {results[0]['build_id']} has no valid finite timestamp",
            results,
        )

    age_hours = (now - float(newest_ts)) / SECONDS_PER_HOUR
    if age_hours > max_stale_hours:
        return (
            False,
            f"newest finished Slack canary build {results[0]['build_id']} is {age_hours:.1f}h old (limit {max_stale_hours:.0f}h)",
            results,
        )

    failed = [r for r in results if not r["passed"]]
    if failed:
        ids = ", ".join(r["build_id"] for r in failed)
        return (
            False,
            f"{len(failed)} of the last {required_nights} Slack canary nightlies failed ({ids})",
            results,
        )

    oldest_ts = results[-1].get("timestamp")
    max_window_hours = max_stale_hours + (required_nights - 1) * 24.0
    if not _is_valid_timestamp(oldest_ts):
        return (
            False,
            f"oldest finished build {results[-1]['build_id']} has no valid finite timestamp",
            results,
        )
    oldest_age_hours = (now - float(oldest_ts)) / SECONDS_PER_HOUR
    if oldest_age_hours > max_window_hours:
        return (
            False,
            f"oldest build {results[-1]['build_id']} in the {required_nights}-night window is {oldest_age_hours:.1f}h old (limit {max_window_hours:.0f}h; missing nights in window)",
            results,
        )

    return (
        True,
        f"last {required_nights}/{required_nights} Slack canary nightlies green (newest {age_hours:.1f}h old)",
        results,
    )


def _format_summary(passed: bool, message: str, results: list[dict[str, Any]]) -> str:
    status = "PASS" if passed else "BLOCKED"
    lines = [
        f"### Slack nightly canary release gate: {status}",
        "",
        message,
        "",
    ]
    if results:
        lines.extend(
            [
                "| Build | Finished (UTC) | Result | Detail |",
                "| --- | --- | --- | --- |",
            ]
        )
        for r in results:
            ts = r.get("timestamp")
            ts_str = "unknown"
            if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                try:
                    ts_str = datetime.datetime.fromtimestamp(
                        ts, tz=datetime.timezone.utc
                    ).strftime("%Y-%m-%d %H:%M")
                except (OverflowError, OSError, ValueError):
                    ts_str = "unknown"
            badge = "GREEN" if r["passed"] else "RED"
            lines.append(
                f"| [{_cell(r['build_id'])}]({r['url']}) | {ts_str} | {badge} | {_cell(r['reason'])} |"
            )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs-prefix", default=DEFAULT_LOGS_PREFIX)
    parser.add_argument("--required-nights", type=int, default=DEFAULT_REQUIRED_NIGHTS)
    parser.add_argument("--max-stale-hours", type=float, default=DEFAULT_MAX_STALE_HOURS)
    parser.add_argument("--cases-file", type=pathlib.Path, default=DEFAULT_CASES_FILE)
    args = parser.parse_args(argv)

    try:
        passed, message, results = check_gate(
            logs_prefix=args.logs_prefix,
            required_nights=args.required_nights,
            max_stale_hours=args.max_stale_hours,
            cases_file=args.cases_file,
        )
    except Exception as exc:  # noqa: BLE001
        summary = f"### Slack nightly canary release gate: ERROR\n\n{_cell(str(exc))}\n"
        print(summary, file=sys.stderr)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write(summary)
        return 1

    summary = _format_summary(passed, message, results)
    print(summary)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(summary)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

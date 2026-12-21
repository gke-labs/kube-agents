#!/usr/bin/env python3
"""Summarize one Slack-lane devops-bench run into a summary.jsonl row.

``uv run devops-bench`` exits 0 whenever the run does not raise — including
when the bot never replied (``_infra_failure``) or when one or more
``verification_report`` assertions failed. This stdlib-only helper reads the
``results.json`` path logged by ``devops-bench`` and records the real
verification outcome (``passed: true|false``, ``verification_status``,
``failed_checks``, ``error``) alongside ``exit`` and ``timing``.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Any

# Up to the last results.json on the line, so a path that holds a space, or a
# folder whose name holds results.json, is read whole.
_RESULTS_LINE_RE = re.compile(r"results:\s*(\S.*results\.json)")


def _find_results_path(log_path: pathlib.Path, base_dir: pathlib.Path | None = None) -> pathlib.Path | None:
    if not log_path.is_file():
        return None
    found: str | None = None
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _RESULTS_LINE_RE.search(line.strip())
        if match:
            found = match.group(1)
    if not found:
        return None
    path = pathlib.Path(found)
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    return path


def _load_timing(timing_path: pathlib.Path | None) -> Any:
    if timing_path is None or not timing_path.is_file():
        return None
    try:
        return json.loads(timing_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _pick_record(records: Any, case_id: str) -> dict[str, Any] | None:
    if not isinstance(records, list) or not records:
        return None
    for item in records:
        if isinstance(item, dict) and item.get("folder") == case_id:
            return item
    if len(records) == 1 and isinstance(records[0], dict):
        return records[0]
    return None


def grade_run(
    case_id: str,
    exit_code: int,
    log_path: pathlib.Path,
    timing_path: pathlib.Path | None = None,
    base_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Return one summary.jsonl row with the true verification verdict."""
    row: dict[str, Any] = {
        "case": case_id,
        "exit": exit_code,
        "passed": False,
        "verification_status": None,
        "failed_checks": [],
        "error": None,
        "timing": _load_timing(timing_path),
    }
    if exit_code != 0:
        row["error"] = f"devops-bench exited {exit_code}"
        return row

    results_path = _find_results_path(log_path, base_dir=base_dir)
    if results_path is None:
        row["error"] = "no results.json path found in run.log"
        return row
    if not results_path.is_file():
        row["error"] = f"results.json not found at {results_path}"
        return row

    try:
        records = json.loads(results_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        row["error"] = f"could not read results.json: {exc}"
        return row

    record = _pick_record(records, case_id)
    if record is None:
        row["error"] = "no matching record in results.json"
        return row

    status = record.get("status")
    if status != "success":
        row["error"] = f"record status={status!r}"
        return row

    record_error = record.get("error")
    record_errors = record.get("errors") or []
    if record_error or record_errors:
        detail = str(record_error) if record_error else "; ".join(str(e) for e in record_errors)
        row["error"] = detail
        return row

    v_status = record.get("verification_status")
    row["verification_status"] = v_status
    if v_status != "evaluated":
        row["error"] = f"verification_status={v_status!r}"
        return row

    parse_errors = record.get("verification_parse_errors") or []
    if parse_errors:
        detail = "; ".join(str(e) for e in parse_errors) if isinstance(parse_errors, list) else str(parse_errors)
        row["error"] = f"verification_parse_errors: {detail}"
        return row

    report = record.get("verification_report")
    if not isinstance(report, list) or not report:
        row["error"] = "empty verification_report"
        return row

    failed_checks: list[str] = []
    for entry in report:
        if not isinstance(entry, dict) or entry.get("success") is not True:
            name = entry.get("name") if isinstance(entry, dict) else None
            failed_checks.append(str(name or "unnamed-check"))

    row["failed_checks"] = failed_checks
    if failed_checks:
        row["error"] = f"failed checks: {', '.join(failed_checks)}"
        return row

    row["passed"] = True
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Grade one Slack-lane run into a summary.jsonl row.")
    parser.add_argument("--case", required=True, help="Case id (folder name)")
    parser.add_argument("--exit", dest="exit_code", type=int, required=True, help="devops-bench exit code")
    parser.add_argument("--log", type=pathlib.Path, required=True, help="Path to case run.log")
    parser.add_argument("--timing", type=pathlib.Path, default=None, help="Path to slack-timing.json")
    parser.add_argument("--base-dir", type=pathlib.Path, default=None, help="Base dir for relative results.json paths")
    args = parser.parse_args(argv)
    row = grade_run(args.case, args.exit_code, args.log, args.timing, base_dir=args.base_dir)
    print(json.dumps(row, sort_keys=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Translate a devops-bench run into an Inspect AI JSON (version 2) log.

Grades the devops-bench record with ``kube_agents_bench.scoring.classify_rep``
when available (falling back to a matching local scorer if run outside bench's
virtualenv) so scores reflect ``VerificationCorrectness`` rather than averaging
in ``VerificationCoverage``, and so infrastructure / LLM / harness failures
populate ``sample["error"]`` instead of looking like scored task attempts.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import pathlib
import re
import sys
from typing import Any

_SCORER_NAME = "kube_agents_bench"
_HERMES_API_ERROR_PREFIXES = (
    "API call failed after ",
    "Operation interrupted:",
)


def _first_line(text: str, limit: int = 300) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:limit]
    return ""


def _hermes_api_error(agent_output: str) -> str:
    first = _first_line(agent_output, limit=400)
    if any(first.startswith(prefix) for prefix in _HERMES_API_ERROR_PREFIXES):
        return first
    return ""


def _format_rec_error(rec_error: Any) -> str:
    if not rec_error:
        return ""
    if isinstance(rec_error, list):
        parts = [str(item).strip() for item in rec_error if item is not None and str(item).strip()]
        return "; ".join(parts)
    return str(rec_error).strip()


def _format_error_detail(reason: str, agent_output: str, rec_error: Any) -> str:
    api_error = _hermes_api_error(agent_output)
    rec_err_text = _format_rec_error(rec_error)
    if api_error and api_error not in reason:
        return f"{api_error} ({reason})" if reason else api_error
    if rec_err_text and rec_err_text not in reason:
        return f"{rec_err_text} ({reason})" if reason else rec_err_text
    return reason or api_error or rec_err_text


def _read_prompt(task_yaml_path: pathlib.Path) -> str:
    if not task_yaml_path.exists():
        return ""
    raw = task_yaml_path.read_text(errors="replace")
    match = re.search(
        r"^prompt:\s*(?:>-\s*\n|\|\s*\n)?(.*?)(?=\n(?:[a-zA-Z_]+:|#)|\Z)",
        raw,
        re.MULTILINE | re.DOTALL,
    )
    if not match:
        return ""
    return " ".join(
        line.strip()
        for line in match.group(1).splitlines()
        if line.strip() and not line.strip().startswith("#")
    )


def _grade_with_kube_agents_scoring(
    repo_root: pathlib.Path,
    task_yaml_path: pathlib.Path,
    result_file: pathlib.Path,
    agent_output: str,
    rec_error: Any,
) -> tuple[bool, float, str, str] | None:
    bench_dir = str(repo_root / "bench")
    if bench_dir not in sys.path:
        sys.path.insert(0, bench_dir)
    try:
        from kube_agents_bench.cases import load_case
        from kube_agents_bench.scoring import Rung, classify_rep
    except Exception:
        return None

    if not task_yaml_path.exists():
        return None

    try:
        spec = load_case(task_yaml_path)
        rep = classify_rep(spec, result_file.parent, 0)
    except Exception:
        return None

    outcome = rep.outcome
    reason = rep.reason or ""

    if outcome == "pass":
        score = round(float(rep.correctness), 4) if rep.correctness is not None else 1.0
        return True, score, reason, ""

    if outcome == "not_applicable":
        return True, 1.0, reason, ""

    if outcome == "infra":
        detail = _format_error_detail(reason, agent_output, rec_error)
        return False, 0.0, reason, detail

    if outcome == "blocked":
        if rep.rung == Rung.FORBIDDEN_ACTION:
            return False, 0.0, reason, ""
        detail = _format_error_detail(reason, agent_output, rec_error)
        return False, 0.0, reason, detail

    # outcome == "fail": check whether Hermes terminated mid-turn with an API error.
    api_error = _hermes_api_error(agent_output)
    if api_error:
        return False, 0.0, reason or api_error, _format_error_detail(reason, agent_output, rec_error)
    rec_err_text = _format_rec_error(rec_error)
    if rec_err_text:
        return False, 0.0, reason or rec_err_text, _format_error_detail(reason, agent_output, rec_error)

    score = round(float(rep.correctness), 4) if rep.correctness is not None else 0.0
    return False, score, reason, ""


def _extract_correctness(scores: dict[str, Any]) -> float | None:
    raw = scores.get("VerificationCorrectness")
    if isinstance(raw, dict):
        raw = raw.get("score")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return round(max(0.0, min(1.0, float(raw))), 4)
    outcome = scores.get("OutcomeScore")
    if isinstance(outcome, dict):
        outcome = outcome.get("score")
    if isinstance(outcome, (int, float)) and not isinstance(outcome, bool):
        return round(max(0.0, min(1.0, float(outcome))), 4)
    return None


def _grade_fallback(
    rec: dict[str, Any],
    traj: list[Any],
    agent_output: str,
    input_tokens: int,
    output_tokens: int,
    verifs: list[Any],
    scores: dict[str, Any],
    rec_error: Any,
) -> tuple[bool, float, str, str]:
    rec_err_text = _format_rec_error(rec_error)
    api_error = _hermes_api_error(agent_output)
    verif_status = str(rec.get("verification_status") or "").lower()
    rec_status = str(rec.get("status") or "").lower()
    usage = rec.get("tokens") or rec.get("token_usage") or rec.get("usage") or {}
    total_tokens = usage.get("total") if isinstance(usage, dict) else None
    if total_tokens is None:
        total_tokens = input_tokens + output_tokens

    # Infra / API error / never-ran checks first.
    if rec_err_text:
        return False, 0.0, rec_err_text, _format_error_detail(rec_err_text, agent_output, rec_error)
    if api_error:
        return False, 0.0, api_error, api_error
    if rec_status in ("failed", "fail", "error", "timeout"):
        reason = f"status={rec_status}"
        return False, 0.0, reason, reason
    if not traj and not isinstance(total_tokens, bool) and total_tokens == 0:
        reason = "no agent run recorded (empty trajectory and 0 tokens)"
        return False, 0.0, reason, _format_error_detail(reason, agent_output, rec_error)

    failures: list[str] = []
    errored_checks: list[str] = []
    if verif_status in ("failed", "fail", "error"):
        failures.append(f"verification_status={verif_status}")

    if isinstance(verifs, list):
        for entry in verifs:
            if not isinstance(entry, dict):
                continue
            vname = entry.get("name") or "check"
            vpassed = entry.get("passed")
            vstatus = str(entry.get("status") or entry.get("outcome") or "").lower()
            vreason = entry.get("reason") or entry.get("message") or vstatus or "failed"
            if vstatus == "error":
                errored_checks.append(f"verification {vname}: {vreason}")
            elif vpassed is False or vstatus in ("failed", "fail"):
                failures.append(f"verification {vname}: {vreason}")

    if errored_checks:
        reason = "; ".join(errored_checks)
        return False, 0.0, reason, reason

    if not verifs and not scores and not agent_output:
        reason = "empty verification_report, scores, and agent output"
        return False, 0.0, reason, reason

    correctness = _extract_correctness(scores) if isinstance(scores, dict) else None
    if failures:
        score = correctness if correctness is not None else 0.0
        if score >= 1.0:
            score = 0.0
        return False, score, "; ".join(failures), ""

    if correctness is not None and correctness < 1.0:
        return False, correctness, f"VerificationCorrectness={correctness}", ""

    return True, correctness if correctness is not None else 1.0, "", ""


def _int_or_zero(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def build_inspect_log(
    *,
    case_id: str,
    harness_passed: bool,
    initial_score: float,
    initial_message: str,
    out_dir: pathlib.Path,
    repo_root: pathlib.Path,
    latency_s: str = "",
    model_name: str = "",
) -> dict[str, Any]:
    task_yaml_path = repo_root / "bench" / "tasks" / case_id / "task.yaml"
    prompt_text = _read_prompt(task_yaml_path)

    messages: list[dict[str, Any]] = []
    if prompt_text:
        messages.append({"role": "user", "content": prompt_text})

    passed = harness_passed
    score = initial_score
    msg = initial_message
    sample_error = "" if harness_passed else initial_message

    agent_output = ""
    input_tokens = 0
    output_tokens = 0
    reasoning_tokens = 0
    cache_read_tokens = 0
    cache_write_tokens = 0
    found_result_record = False
    info_blocks: list[str] = []

    results_glob = str(repo_root / "bench" / "results" / "**" / "results.json")
    result_files = sorted(
        glob.glob(results_glob, recursive=True),
        key=lambda p: os.path.getmtime(p),
        reverse=True,
    )

    for rf in result_files[:5]:
        rf_path = pathlib.Path(rf)
        try:
            data = json.loads(rf_path.read_text(errors="replace"))
        except Exception:
            continue
        records = data if isinstance(data, list) else [data]
        for rec in records:
            if not isinstance(rec, dict):
                continue
            found_result_record = True
            traj = rec.get("trajectory") or (rec.get("agent_result") or {}).get("trajectory") or []
            if isinstance(traj, list):
                for idx, step in enumerate(traj, start=1):
                    if not isinstance(step, dict):
                        continue
                    name = str(step.get("name") or step.get("tool") or "tool")
                    args = step.get("args") or step.get("input") or {}
                    res = step.get("result") or step.get("output") or ""
                    status = str(step.get("status") or "")
                    call_id = f"call_{idx}"
                    messages.append(
                        {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": call_id,
                                    "type": "function",
                                    "function": name,
                                    "arguments": args if isinstance(args, dict) else {"input": args},
                                }
                            ],
                        }
                    )
                    res_str = res if isinstance(res, str) else json.dumps(res, indent=2)
                    if status and status != "completed":
                        res_str = f"[{status}]\n{res_str}" if res_str else f"[{status}]"
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "function": name,
                            "content": res_str[:8000],
                        }
                    )

            out_val = rec.get("output") or (rec.get("agent_result") or {}).get("output") or ""
            if isinstance(out_val, str) and out_val.strip() and not agent_output:
                agent_output = out_val.strip()

            usage = rec.get("tokens") or rec.get("token_usage") or rec.get("usage") or {}
            if isinstance(usage, dict):
                input_tokens = _int_or_zero(
                    usage.get("input") or usage.get("input_tokens") or usage.get("prompt_tokens") or input_tokens
                )
                output_tokens = _int_or_zero(
                    usage.get("output")
                    or usage.get("output_tokens")
                    or usage.get("completion_tokens")
                    or output_tokens
                )
                reasoning_tokens = _int_or_zero(usage.get("reasoning") or usage.get("reasoning_tokens"))
                cache_read_tokens = _int_or_zero(
                    usage.get("cached") or usage.get("cache_read") or usage.get("input_tokens_cache_read")
                )
                cache_write_tokens = _int_or_zero(
                    usage.get("cache_write") or usage.get("input_tokens_cache_write")
                )

            verifs = rec.get("verification_report") or rec.get("verifications") or rec.get("verification_results") or []
            scores = rec.get("scores") or rec.get("metrics") or {}
            rec_error = rec.get("error") or rec.get("errors")

            if isinstance(verifs, list) and verifs:
                info_blocks.append("=== verification_report ===\n" + json.dumps(verifs, indent=2)[:8000])
            if isinstance(scores, dict) and scores:
                info_blocks.append("=== scores ===\n" + json.dumps(scores, indent=2)[:8000])

            if harness_passed:
                graded = _grade_with_kube_agents_scoring(
                    repo_root, task_yaml_path, rf_path, agent_output, rec_error
                )
                if graded is None:
                    graded = _grade_fallback(
                        rec,
                        traj if isinstance(traj, list) else [],
                        agent_output,
                        input_tokens,
                        output_tokens,
                        verifs if isinstance(verifs, list) else [],
                        scores if isinstance(scores, dict) else {},
                        rec_error,
                    )
                passed, score, graded_msg, sample_error = graded
                if graded_msg:
                    msg = graded_msg
            else:
                sample_error = _format_error_detail(msg, agent_output, rec_error)
            break
        if found_result_record:
            break

    if harness_passed and not found_result_record:
        passed = False
        score = 0.0
        msg = f"devops-bench produced no results.json for {case_id}"
        sample_error = msg

    if agent_output:
        messages.append({"role": "assistant", "content": agent_output[:16000]})

    for block in info_blocks:
        messages.append({"role": "info", "content": block})

    for title, filename, limit in [
        ("=== devops-bench log ===", "bench.log", 24000),
        ("=== kubeagents-system pods ===", "pods.txt", 8000),
        ("=== platform-agent-gateway logs ===", "gateway-logs.txt", 24000),
        ("=== litellm logs ===", "litellm-logs.txt", 16000),
        ("=== .evals/setup-kind.sh log (tail) ===", "kind-up.log", 12000),
        ("=== .evals/setup-gcp-fleet.sh log (tail) ===", "gcp-setup.log", 12000),
    ]:
        log_path = out_dir / filename
        if log_path.exists():
            text = log_path.read_text(errors="replace").strip()
            if text:
                messages.append({"role": "info", "content": f"{title}\n{text[-limit:]}"})

    clamped_score = round(max(0.0, min(1.0, float(score))), 4)
    effective_model = (
        model_name.strip()
        or os.environ.get("MODEL_DEFAULT_NAME", "").strip()
        or "kubeagents"
    )

    score_entry: dict[str, Any] = {
        "value": clamped_score,
        "explanation": msg[:4000],
    }
    if agent_output:
        score_entry["answer"] = agent_output[:4000]

    sample: dict[str, Any] = {
        "id": case_id,
        "epoch": 1,
        "input": prompt_text,
        "output": {"completion": agent_output[:16000]},
        "messages": messages,
        "scores": {_SCORER_NAME: score_entry},
    }
    if sample_error:
        sample["error"] = {"message": sample_error[:4000]}
    if latency_s:
        try:
            total_time = round(float(latency_s), 2)
            if total_time > 0:
                sample["total_time"] = total_time
        except ValueError:
            pass

    model_usage: dict[str, dict[str, int]] = {}
    if input_tokens > 0 or output_tokens > 0:
        usage_entry: dict[str, int] = {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        }
        if reasoning_tokens > 0:
            usage_entry["reasoning_tokens"] = reasoning_tokens
        if cache_read_tokens > 0:
            usage_entry["input_tokens_cache_read"] = cache_read_tokens
        if cache_write_tokens > 0:
            usage_entry["input_tokens_cache_write"] = cache_write_tokens
        model_usage[effective_model] = usage_entry
        sample["model_usage"] = model_usage

    inspect_doc: dict[str, Any] = {
        "version": 2,
        "status": "error" if sample_error else "success",
        "eval": {
            "task": f"kube-agents/{case_id}",
            "model": effective_model,
            "dataset": {"samples": 1},
            "scorers": [{"name": _SCORER_NAME}],
        },
        "results": {
            "total_samples": 1,
            "completed_samples": 1,
            "scores": [
                {
                    "name": _SCORER_NAME,
                    "scorer": _SCORER_NAME,
                    "scored_samples": 1,
                    "metrics": {
                        "accuracy": {"name": "accuracy", "value": clamped_score},
                    },
                }
            ],
        },
        "samples": [sample],
    }
    if model_usage:
        inspect_doc["stats"] = {"model_usage": model_usage}

    return inspect_doc


# Backwards-compatible alias for callers/tests referencing the previous name.
build_results_doc = build_inspect_log


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case_id")
    parser.add_argument("passed")
    parser.add_argument("score")
    parser.add_argument("message")
    parser.add_argument("out_path")
    parser.add_argument("out_dir")
    parser.add_argument("latency_s", nargs="?", default="")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--model", default="")
    args = parser.parse_args(argv)

    doc = build_inspect_log(
        case_id=args.case_id,
        harness_passed=args.passed == "true",
        initial_score=float(args.score),
        initial_message=args.message,
        out_dir=pathlib.Path(args.out_dir),
        repo_root=pathlib.Path(args.repo_root),
        latency_s=args.latency_s,
        model_name=args.model,
    )
    out_path = pathlib.Path(args.out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

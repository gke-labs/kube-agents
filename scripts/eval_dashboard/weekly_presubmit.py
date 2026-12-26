#!/usr/bin/env python3
"""Weekly presubmit full-run health and red-run breakdown from data.json.

Stdlib-only, reads data.json only (no GitHub API, no secrets). Computes a
Sun-Sun UTC 7-day window and the prior 7-day week for week-over-week deltas.
"""
from __future__ import annotations

import argparse, json, pathlib, sys
from collections import Counter
from datetime import date, datetime, timedelta, timezone

try:
    from . import classify, health, tiers
except ImportError:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import classify, health, tiers

UTC, DAYS_PER_WEEK, CLASSIFY_LOOKBACK_DAYS, _UNSET = timezone.utc, 7, 2, object()
WEEK, CLASSIFY_LOOKBACK = timedelta(days=DAYS_PER_WEEK), timedelta(days=CLASSIFY_LOOKBACK_DAYS)
PERCENT_SCALE, SECONDS_PER_HOUR, PCT_DECIMALS, HOURS_DECIMALS = 100.0, 3600.0, 1, 2
DATE_PREFIX_LEN, ISO_TS_FMT, JSON_INDENT = 10, "%Y-%m-%dT%H:%M:%SZ", 2
OUT_JSON_NAME, OUT_MD_NAME = "weekly-presubmit.json", "weekly-presubmit.md"
BUCKET_PR_CAUSED, BUCKET_CONFIRMED_FLAKES, BUCKET_SHARED_MAIN, BUCKET_INFRA, BUCKET_UNCLASSIFIED = (
    "pr_caused_candidates", "confirmed_flakes", "shared_main", "infra", "unclassified",
)
FALSE_RED_BUCKETS = (BUCKET_CONFIRMED_FLAKES, BUCKET_SHARED_MAIN, BUCKET_INFRA)

INFRA_BUCKETS = (
    classify.CLS_STORM, classify.CLS_FIXTURE_DRIFT, classify.CLS_FORGE, classify.CLS_CEILING, classify.CLS_NOT_INDEPENDENT,
    classify.CLS_SETUP, health.LOST_PODS, classify.CLS_DEADLINE, classify.VERDICT_NOT_EVALUATED,
)
_UNGRADED_INFRA = (classify.CLS_STORM, classify.CLS_CEILING, classify.CLS_FORGE, classify.CLS_FIXTURE_DRIFT, classify.CLS_NOT_INDEPENDENT)
_PRE_KEYS = {classify.CLS_SETUP: "setup_death", health.LOST_PODS: "lost_pod", classify.CLS_DEADLINE: "deadline_kill"}

def default_week_end(runs: list[health.Run], fallback: datetime | None = None) -> date:
    ts = max((r.finished or r.started for r in runs if r.finished or r.started), default=None) or fallback or datetime.now(UTC)
    day = ts.astimezone(UTC).date()
    return day - timedelta(days=day.isoweekday() % DAYS_PER_WEEK)

def default_roster() -> health.Roster | None:
    try: return health.Roster.from_file() if health.BLOCKING_ROSTER_FILE.is_file() else None
    except (OSError, SystemExit): return None

def _is_int(v) -> bool: return isinstance(v, int) and not isinstance(v, bool)
def _prs(runs) -> set[int]: return {r.pr for r in runs if _is_int(r.pr)}
def _sha_key(raw: dict) -> tuple[int, str] | None:
    pr, sha = raw.get("pr"), raw.get("head_sha")
    return (pr, sha) if _is_int(pr) and isinstance(sha, str) and sha else None

def _pre_verdict(raw: dict, run: health.Run) -> str | None:
    if run.lost_pod: return health.LOST_PODS
    if run.deadline_kill or classify.is_deadline_kill(raw): return classify.CLS_DEADLINE
    return classify.CLS_SETUP if (run.setup_death or classify.is_setup_death(raw)) else None

def _pct(num: int, den: int) -> float | None: return round(PERCENT_SCALE * num / den, PCT_DECIMALS) if den else None
def _diff(cur, prev, ndigits: int | None = None):
    return None if cur is None or prev is None else (round(cur - prev, ndigits) if ndigits is not None else cur - prev)

def _classify_red(raw: dict, run: health.Run, all_raw: list[dict], green_shas: set, roster: health.Roster | None, now: datetime | None = None) -> tuple[str, str | None]:
    if run.not_evaluated:
        return BUCKET_INFRA, classify.VERDICT_NOT_EVALUATED
    if pre := _pre_verdict(raw, run):
        return BUCKET_INFRA, pre
    res = classify.classify_run(raw, all_raw, now=now, admitted=roster.at(run.started or run.finished) if roster is not None else None)
    if res.get("cls") == classify.CLS_FORGE:
        return BUCKET_INFRA, classify.CLS_FORGE
    flake = (BUCKET_CONFIRMED_FLAKES, None) if _sha_key(raw) in green_shas else None
    adm = [c for c in res["cases"] if c["admitted"]]
    if failed := [c for c in adm if c["outcome"] == classify.OUTCOME_FAILED]:
        classes = {c["cls"] for c in failed}
        if classify.CLS_ONLY_THIS_PR in classes:
            return flake or (BUCKET_PR_CAUSED, None)
        if classify.CLS_SHARED in classes:
            return BUCKET_SHARED_MAIN, None
        return (BUCKET_INFRA, classify.CLS_STORM) if classify.CLS_STORM in classes else (flake or (BUCKET_UNCLASSIFIED, None))
    if res.get("verdict") == classify.VERDICT_INFRA:
        ungraded = [c for c in adm if c["outcome"] == classify.OUTCOME_INFRA]
        if kind := next((k for k in _UNGRADED_INFRA if k in {c["cls"] for c in ungraded}), None):
            return BUCKET_INFRA, kind
        if ungraded and run.storm_reps > 0:
            return BUCKET_INFRA, classify.CLS_STORM
    return flake or (BUCKET_UNCLASSIFIED, None)

def _per_case_table(concluded_pairs: list[tuple[dict, health.Run]]) -> list[dict]:
    by_case: dict[str, dict] = {}
    for raw, _ in concluded_pairs:
        for task in classify.run_tasks(raw):
            if not isinstance(name := task.get("name"), str) or not name:
                continue
            kinds = [classify.rep_kind(rep) for rep in classify.task_reps(task)]
            passes, fails = kinds.count(classify.REP_PASS), kinds.count(classify.REP_FAIL)
            graded = passes + fails
            row = by_case.setdefault(name, {"case": name, "graded_reps": 0, "failed_reps": 0, "partial_failures": 0, "collapses": 0, "infra_reps": 0})
            row["graded_reps"] += graded
            row["failed_reps"] += fails
            row["infra_reps"] += len(kinds) - graded
            if graded >= health.PR_CAUSED_MIN_GRADED_REPS and fails:
                row["collapses" if passes == 0 else "partial_failures"] += 1
    return sorted(({**r, "fail_pct": _pct(r["failed_reps"], r["graded_reps"])} for r in by_case.values()), key=lambda r: (-r["failed_reps"], -r["infra_reps"], r["case"]))

def summarize_week(pairs: list, all_raw: list[dict], green_shas: set, start: datetime, end: datetime, roster: health.Roster | None, now: datetime | None = None) -> dict:
    in_week = [(raw, r) for raw, r in pairs if (ts := r.finished or r.started) is not None and start <= ts < end]
    vol, red_c, infra_sub = Counter(), Counter(), dict.fromkeys(INFRA_BUCKETS, 0)
    concluded_pairs, pr_caused, false_reds = [], [], []
    for raw, r in in_week:
        if r.result not in (health.RUN_SUCCESS, health.RUN_FAILURE):
            vol["aborted"] += 1
            continue
        if classify.is_merge_conflict(raw):
            vol["merge_conflicts"] += 1
            continue
        if r.not_evaluated:
            vol["not_evaluated"] += 1
        elif pre := _pre_verdict(raw, r):
            vol[_PRE_KEYS[pre]] += 1
        elif r.full:
            concluded_pairs.append((raw, r))
            vol["green" if r.result == health.RUN_SUCCESS else "red"] += 1
        else:
            vol["revalidated" if r.result == health.RUN_SUCCESS else "pre_eval_failure"] += 1
        if r.result == health.RUN_FAILURE:
            bucket, sub = _classify_red(raw, r, all_raw, green_shas, roster, now=now)
            if bucket == BUCKET_PR_CAUSED:
                pr_caused.append(r)
            else:
                if bucket in FALSE_RED_BUCKETS:
                    false_reds.append(r)
                if bucket == BUCKET_INFRA and sub:
                    infra_sub[sub] += 1
                else:
                    red_c[bucket] += 1
    concluded = [r for _, r in concluded_pairs]
    walls = [r.wall_clock.total_seconds() for r in concluded if r.wall_clock is not None]
    p50, p90 = (health.percentile(walls, q) for q in health.WALL_CLOCK_PERCENTILES)
    total_reds = len(pr_caused) + len(false_reds) + red_c[BUCKET_UNCLASSIFIED]
    active_prs, false_prs = _prs(r for _, r in in_week), _prs(false_reds)
    false_wall_s = sum(r.wall_clock.total_seconds() for r in false_reds if r.wall_clock is not None)
    pre_infra = {k: vol[k] for k in _PRE_KEYS.values()}
    return {
        "start": start.strftime(ISO_TS_FMT), "end": end.strftime(ISO_TS_FMT),
        "volume": {"total": len(in_week), "aborted": vol["aborted"], "merge_conflicts": vol["merge_conflicts"], "pre_verdict_infra": {"total": sum(pre_infra.values()), **pre_infra}, "not_evaluated": vol["not_evaluated"], "concluded_full": {"total": len(concluded), "green": vol["green"], "red": vol["red"]}, "revalidated": vol["revalidated"], "pre_eval_failure": vol["pre_eval_failure"]},
        "full_run_health": {"distinct_prs": len(_prs(concluded)), "green_rate_pct": _pct(vol["green"], len(concluded)), "wall_clock_p50_s": int(round(p50)) if p50 is not None else None, "wall_clock_p90_s": int(round(p90)) if p90 is not None else None},
        "red_breakdown": {"total_reds": total_reds, BUCKET_PR_CAUSED: {"count": len(pr_caused), "prs": sorted(_prs(pr_caused))}, BUCKET_CONFIRMED_FLAKES: red_c[BUCKET_CONFIRMED_FLAKES], BUCKET_SHARED_MAIN: red_c[BUCKET_SHARED_MAIN], BUCKET_INFRA: {"total": sum(infra_sub.values()), **infra_sub}, BUCKET_UNCLASSIFIED: red_c[BUCKET_UNCLASSIFIED]},
        "developer_impact": {"false_reds": len(false_reds), "false_red_share_pct": _pct(len(false_reds), total_reds), "active_prs": len(active_prs), "false_red_prs": len(false_prs), "false_red_pr_pct": _pct(len(false_prs), len(active_prs)), "false_red_wall_hours": round(false_wall_s / SECONDS_PER_HOUR, HOURS_DECIMALS)},
        "cases": _per_case_table(concluded_pairs),
    }

def build_report(data: dict, week_end: date | None = None, roster=_UNSET) -> dict:
    all_raw = [r for r in tiers.presubmit_runs(data.get("runs")) if isinstance(r, dict)]
    pairs = [(raw, health.Run(raw)) for raw in all_raw]
    res_roster = default_roster() if roster is _UNSET else roster
    end_day = week_end or default_week_end([r for _, r in pairs], classify.parse_iso(data.get("generated_at")))
    end_dt = datetime(end_day.year, end_day.month, end_day.day, tzinfo=UTC)
    start_dt = end_dt - WEEK
    green_shas = {k for raw, r in pairs if r.result == health.RUN_SUCCESS and (r.full or r.eval_verdict == health.GREEN) and (k := _sha_key(raw))}
    classify_start = start_dt - WEEK - CLASSIFY_LOOKBACK
    classify_runs = [raw for raw, r in pairs if (ts := r.finished or r.started) is not None and classify_start <= ts <= end_dt]
    cur = summarize_week(pairs, classify_runs, green_shas, start_dt, end_dt, res_roster, now=end_dt)
    prev = summarize_week(pairs, classify_runs, green_shas, start_dt - WEEK, start_dt, res_roster, now=end_dt)
    cv, pv, ch, ph, cr, pr, ci, pi = cur["volume"], prev["volume"], cur["full_run_health"], prev["full_run_health"], cur["red_breakdown"], prev["red_breakdown"], cur["developer_impact"], prev["developer_impact"]
    deltas = {
        "total_runs": cv["total"] - pv["total"], "concluded_full": cv["concluded_full"]["total"] - pv["concluded_full"]["total"], "distinct_prs": ch["distinct_prs"] - ph["distinct_prs"],
        "green_rate_pts": _diff(ch["green_rate_pct"], ph["green_rate_pct"], PCT_DECIMALS), "wall_clock_p50_s": _diff(ch["wall_clock_p50_s"], ph["wall_clock_p50_s"]), "wall_clock_p90_s": _diff(ch["wall_clock_p90_s"], ph["wall_clock_p90_s"]),
        "total_reds": cr["total_reds"] - pr["total_reds"], BUCKET_PR_CAUSED: cr[BUCKET_PR_CAUSED]["count"] - pr[BUCKET_PR_CAUSED]["count"], BUCKET_CONFIRMED_FLAKES: cr[BUCKET_CONFIRMED_FLAKES] - pr[BUCKET_CONFIRMED_FLAKES],
        BUCKET_SHARED_MAIN: cr[BUCKET_SHARED_MAIN] - pr[BUCKET_SHARED_MAIN], "infra_reds": cr[BUCKET_INFRA]["total"] - pr[BUCKET_INFRA]["total"], BUCKET_UNCLASSIFIED: cr[BUCKET_UNCLASSIFIED] - pr[BUCKET_UNCLASSIFIED],
        "false_reds": ci["false_reds"] - pi["false_reds"], "false_red_share_pts": _diff(ci["false_red_share_pct"], pi["false_red_share_pct"], PCT_DECIMALS), "false_red_prs": ci["false_red_prs"] - pi["false_red_prs"],
        "false_red_pr_pts": _diff(ci["false_red_pr_pct"], pi["false_red_pr_pct"], PCT_DECIMALS), "false_red_wall_hours": _diff(ci["false_red_wall_hours"], pi["false_red_wall_hours"], HOURS_DECIMALS),
    }
    return {"week_end": end_day.isoformat(), "week": cur, "prior_week": prev, "deltas": deltas}

def render_markdown(report: dict) -> str:
    w, p, d = report["week"], report["prior_week"], report["deltas"]
    wv, pv, wh, ph, wr, pr, wi, pi = w["volume"], p["volume"], w["full_run_health"], p["full_run_health"], w["red_breakdown"], p["red_breakdown"], w["developer_impact"], p["developer_impact"]
    def pct(v): return "n/a" if v is None else f"{v:.1f}%"
    def mins(s): return "n/a" if s is None else f"{round(s / health.SECONDS_PER_MINUTE)}m"
    def dl(v, suf="", div=1.0, dec=0): return "n/a" if v is None else (f"{v / div:+.{dec}f}{suf}" if dec else f"{round(v / div):+d}{suf}")
    def tbl(h, rs): return ["| " + " | ".join(h) + " |", "| " + " | ".join(["---"] * len(h)) + " |"] + ["| " + " | ".join(map(str, r)) + " |" for r in rs]
    def cf(v): return f"{v['total']} ({v['green']} / {v['red']})"
    def pv3(v): return f"{v['total']} ({v['setup_death']}/{v['lost_pod']}/{v['deadline_kill']})"
    prs, h4 = ", ".join(f"#{n}" for n in wr[BUCKET_PR_CAUSED]["prs"]) or "none", ["Metric", "This Week", "Prior Week", "WoW"]
    lines = [
        f"# Weekly Presubmit Full-Run Report ({w['start'][:DATE_PREFIX_LEN]} to {w['end'][:DATE_PREFIX_LEN]} UTC)", f"Prior week: {p['start'][:DATE_PREFIX_LEN]} to {p['end'][:DATE_PREFIX_LEN]} UTC.", "", "## Volume Split",
        *tbl(h4, [["Total presubmit runs", wv["total"], pv["total"], dl(d["total_runs"])], ["Concluded full (GREEN / RED)", cf(wv["concluded_full"]), cf(pv["concluded_full"]), dl(d["concluded_full"])], ["Revalidated", wv["revalidated"], pv["revalidated"], dl(wv["revalidated"] - pv["revalidated"])], ["Pre-eval failures", wv["pre_eval_failure"], pv["pre_eval_failure"], dl(wv["pre_eval_failure"] - pv["pre_eval_failure"])], ["Aborted runs", wv["aborted"], pv["aborted"], dl(wv["aborted"] - pv["aborted"])], ["Merge conflicts (excluded)", wv["merge_conflicts"], pv["merge_conflicts"], dl(wv["merge_conflicts"] - pv["merge_conflicts"])], ["Pre-verdict infra (setup/lost/deadline)", pv3(wv["pre_verdict_infra"]), pv3(pv["pre_verdict_infra"]), dl(wv["pre_verdict_infra"]["total"] - pv["pre_verdict_infra"]["total"])], ["Not evaluated", wv["not_evaluated"], pv["not_evaluated"], dl(wv["not_evaluated"] - pv["not_evaluated"])]]),
        "", "## Full-Run Health",
        *tbl(h4, [["Distinct PRs", wh["distinct_prs"], ph["distinct_prs"], dl(d["distinct_prs"])], ["Green rate", pct(wh["green_rate_pct"]), pct(ph["green_rate_pct"]), dl(d["green_rate_pts"], " pts", dec=PCT_DECIMALS)], ["Wall-clock p50", mins(wh["wall_clock_p50_s"]), mins(ph["wall_clock_p50_s"]), dl(d["wall_clock_p50_s"], "m", health.SECONDS_PER_MINUTE)], ["Wall-clock p90", mins(wh["wall_clock_p90_s"]), mins(ph["wall_clock_p90_s"]), dl(d["wall_clock_p90_s"], "m", health.SECONDS_PER_MINUTE)]]),
        "", "## Red-Run Breakdown",
        *tbl(["Bucket", "This Week", "Prior Week", "WoW"], [["Total red runs", wr["total_reds"], pr["total_reds"], dl(d["total_reds"])], [f"PR-caused candidates (PRs: {prs})", wr[BUCKET_PR_CAUSED]["count"], pr[BUCKET_PR_CAUSED]["count"], dl(d[BUCKET_PR_CAUSED])], ["Confirmed flakes (same PR+SHA green)", wr[BUCKET_CONFIRMED_FLAKES], pr[BUCKET_CONFIRMED_FLAKES], dl(d[BUCKET_CONFIRMED_FLAKES])], ["Shared / main", wr[BUCKET_SHARED_MAIN], pr[BUCKET_SHARED_MAIN], dl(d[BUCKET_SHARED_MAIN])], ["Infra (total)", wr[BUCKET_INFRA]["total"], pr[BUCKET_INFRA]["total"], dl(d["infra_reds"])], *[[f"  - {k}", wr[BUCKET_INFRA][k], pr[BUCKET_INFRA][k], dl(wr[BUCKET_INFRA][k] - pr[BUCKET_INFRA][k])] for k in INFRA_BUCKETS], ["Unclassified", wr[BUCKET_UNCLASSIFIED], pr[BUCKET_UNCLASSIFIED], dl(d[BUCKET_UNCLASSIFIED])]]),
        "", "## Developer Impact",
        *tbl(h4, [["False-red share", f"{pct(wi['false_red_share_pct'])} ({wi['false_reds']}/{wr['total_reds']})", f"{pct(pi['false_red_share_pct'])} ({pi['false_reds']}/{pr['total_reds']})", dl(d["false_red_share_pts"], " pts", dec=PCT_DECIMALS)], ["PRs hit by >=1 false red", f"{wi['false_red_prs']}/{wi['active_prs']} ({pct(wi['false_red_pr_pct'])})", f"{pi['false_red_prs']}/{pi['active_prs']} ({pct(pi['false_red_pr_pct'])})", dl(d["false_red_pr_pts"], " pts", dec=PCT_DECIMALS)], ["Wall-clock hours on false reds", f"{wi['false_red_wall_hours']:.1f}h", f"{pi['false_red_wall_hours']:.1f}h", dl(d["false_red_wall_hours"], "h", dec=PCT_DECIMALS)]]),
        "", "## Per-Case Breakdown (Full Runs)",
    ]
    lines += tbl(["Case", "Graded", "Failed", "Fail %", "Partial", "Collapses", "Infra"], [[c["case"], c["graded_reps"], c["failed_reps"], pct(c["fail_pct"]), c["partial_failures"], c["collapses"], c["infra_reps"]] for c in w["cases"]]) if w["cases"] else ["_No full runs recorded in this week._"]
    return "\n".join(lines) + "\n"

def main(argv=None, roster=_UNSET) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--data", required=True, type=pathlib.Path, help="data.json written by collect.py")
    p.add_argument("--week-end", type=date.fromisoformat, help="week end YYYY-MM-DD (default: latest Sunday 00:00Z <= max run)")
    p.add_argument("--json-out", type=pathlib.Path, help="optional path to write JSON report")
    p.add_argument("--md-out", type=pathlib.Path, help="optional path to write Markdown report")
    args = p.parse_args(argv)
    if (data := health.load_json(args.data)) is None:
        print(f"ERROR: could not read JSON object from {args.data}", file=sys.stderr)
        return 1
    report = build_report(data, week_end=args.week_end, roster=roster)
    md = render_markdown(report)
    for out, body in ((args.json_out, json.dumps(report, indent=JSON_INDENT) + "\n"), (args.md_out, md)):
        if out:
            out.parent.mkdir(parents=True, exist_ok=True); out.write_text(body)
    if not args.json_out and not args.md_out: sys.stdout.write(md)
    return 0

if __name__ == "__main__":
    sys.exit(main())

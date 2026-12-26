"""Unit tests for scripts/eval_dashboard/weekly_presubmit.py."""

import contextlib, io, json, pathlib, tempfile, unittest, unittest.mock
from datetime import date, datetime, timedelta, timezone
import yaml
from eval_dashboard import classify, health, weekly_presubmit as wp

UTC, ROSTER = timezone.utc, health.Roster.fixed({"case-a", "case-b", "case-c"})
WORKFLOW = pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci-health.yml"
def _ts(day: int, h: int = 0, m: int = 0) -> datetime: return datetime(2026, 11, day, h, m, tzinfo=UTC)
def _rep(res: str, reason: str | None = None, n: int = 1) -> dict: return {"n": n, "result": res, "reason": reason}
def _task(name: str, reps: list[dict]) -> dict:
    res = "pass" if all(r["result"] == "pass" for r in reps) else ("infra" if all(r["result"] == "infra" for r in reps) else "fail")
    return {"name": name, "result": res, "reps": reps}
def _t3(name: str, res: str) -> dict: return _task(name, [_rep(res, None if res == "pass" else "wrong output", i) for i in (1, 2, 3)])
def _run(bid: str, pr: int | None, finish: datetime, res: str = "SUCCESS", dur: int = 3600, tasks=None, **kw) -> dict:
    return {
        "build_id": bid, "tier": kw.pop("tier", "presubmit"), "pr": pr, "head_sha": kw.pop("head_sha", f"sha{bid}"),
        "started": (finish - timedelta(seconds=dur)).strftime("%Y-%m-%dT%H:%M:%SZ"), "finished": finish.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "result": res, "eval_verdict": kw.pop("eval_verdict", "GREEN" if res == "SUCCESS" else ("RED" if tasks else None)),
        "duration_s": dur, "tasks": tasks or [], **kw,
    }


class WeeklyPresubmitTest(unittest.TestCase):
    def _assert_vol(self, v: dict) -> None:
        self.assertEqual(v["aborted"] + v["merge_conflicts"] + v["pre_verdict_infra"]["total"] + v["not_evaluated"] + v["concluded_full"]["total"] + v["revalidated"] + v["pre_eval_failure"], v["total"])

    def test_week_boundaries_exclusions_and_wow_deltas(self):
        runs = [
            _run("p1", 10, _ts(10, 12), "SUCCESS", 1800, [_t3("case-a", "pass")]),
            _run("p2", 11, _ts(12, 12), "FAILURE", 3600, [_t3("case-a", "fail")]),
            _run("w1", 20, _ts(15, 0), "SUCCESS", 2400, [_t3("case-a", "pass")]),
            _run("w2", 21, _ts(21, 23, 59), "SUCCESS", 4800, [_t3("case-a", "pass")]),
            _run("after", 22, _ts(22, 0), "SUCCESS", 1200, [_t3("case-a", "pass")]),
            _run("n1", None, _ts(18, 2), "FAILURE", 3600, [_t3("case-a", "fail")], tier="nightly"),
            _run("g1", 23, _ts(18, 3), "FAILURE", 3600, [_t3("case-a", "fail")], tier="gitlab"),
            _run("s1", 24, _ts(18, 4), "FAILURE", 3600, [_t3("case-a", "fail")], tier="install-smoke"),
            _run("ab", 25, _ts(18, 5), "ABORTED", 600, [_t3("case-a", "fail")]),
            _run("mc", 26, _ts(18, 6), "FAILURE", 90, [], merge_conflict=True),
        ]
        rep = wp.build_report({"runs": runs}, roster=ROSTER)
        w, d = rep["week"], rep["deltas"]
        for wk in (w, rep["prior_week"]): self._assert_vol(wk["volume"])
        self.assertEqual((rep["week_end"], w["volume"]["total"], w["volume"]["aborted"], w["volume"]["merge_conflicts"]), ("2026-11-22", 4, 1, 1))
        self.assertEqual((w["volume"]["concluded_full"], w["red_breakdown"]["total_reds"], w["full_run_health"]["green_rate_pct"]), ({"total": 2, "green": 2, "red": 0}, 0, 100.0))
        self.assertEqual((d["green_rate_pts"], d["total_reds"], w["cases"][0]["failed_reps"]), (50.0, -1, 0))

    def test_red_buckets_confirmed_flake_and_developer_impact(self):
        t0, st = _ts(18, 12), [_rep("infra", "KUBE_AGENTS_INFRA_FAILURE: http 429", i) for i in (1, 2, 3)]
        runs = [_run(f"ok{i}", 100 + i, t0 - timedelta(hours=3 - i), "SUCCESS", 1800, [_t3("case-a", "pass"), _t3("case-b", "pass")]) for i in range(3)] + [
            _run("r_pr", 201, t0, "FAILURE", 3600, [_t3("case-a", "fail")], head_sha="aaa1111"),
            _run("r_flk", 202, t0 + timedelta(minutes=10), "FAILURE", 3600, [_t3("case-a", "fail")], head_sha="bbb2222"),
            _run("g_flk", 202, _ts(22, 1), "SUCCESS", 1800, [_t3("case-a", "pass")], head_sha="bbb2222"),
            *[_run(f"sh{i}", 203 + i, t0 + timedelta(hours=1), "FAILURE", 1800, [_t3("case-b", "fail")]) for i in range(3)],
            _run("i_st", 210, _ts(18, 14), "FAILURE", 3600, [_task("case-a", st), _task("case-b", st)]),
            _run("i_fx", 211, _ts(18, 14), "FAILURE", 1800, [_task("case-a", [_rep("infra", "nothing to grade (fixture-drift:role-x: bad)")])]),
            _run("i_fg", 212, _ts(18, 14), "FAILURE", 1800, [_task("case-a", [_rep("infra", f"{classify.FORGE_UNAVAILABLE_MARKER}: 502")])]),
            _run("i_cl", 213, _ts(18, 14), "FAILURE", 1800, [_task("case-a", [_rep("infra", f"{classify.DELEGATION_CEILING_MARKER}: wait")])]),
            _run("i_ni", 219, _ts(18, 14), "FAILURE", 1800, [_task("case-a", [_rep("infra", f"{classify.NOT_INDEPENDENT_MARKER}: set aside (earlier cards)")])]),
            _run("i_su", 214, _ts(18, 14), "FAILURE", 120, []),
            _run("i_lp", 215, _ts(18, 14), "FAILURE", 900, [], pod_last_event="NodeNotReady"),
            _run("i_dk", 216, _ts(18, 14), "FAILURE", 21600, [], eval_verdict=None),
            _run("i_ne", 217, _ts(18, 14), "FAILURE", 1800, [_task("case-a", st)], eval_outcome="not_evaluated"),
            _run("r_uc", 218, _ts(18, 14), "FAILURE", 1800, [_t3("case-c", "fail")]),
        ]
        rep = wp.build_report({"runs": runs}, week_end=date(2026, 11, 22), roster=ROSTER)
        rb, di = rep["week"]["red_breakdown"], rep["week"]["developer_impact"]
        self._assert_vol(rep["week"]["volume"])
        self.assertEqual((rb["pr_caused_candidates"], rb["confirmed_flakes"], rb["shared_main"], rb["unclassified"], rb["total_reds"]), ({"count": 1, "prs": [201]}, 1, 3, 1, 15))
        self.assertEqual({k: rb["infra"][k] for k in wp.INFRA_BUCKETS}, dict.fromkeys(wp.INFRA_BUCKETS, 1))
        self.assertEqual((di["false_reds"], di["false_red_share_pct"], di["false_red_prs"], di["false_red_wall_hours"]), (13, round(1300 / 15, 1), 13, 12.28))
        self.assertIn("#201", wp.render_markdown(rep))

    def test_unclassified_zero_task_not_false_red_and_volume_partition(self):
        rep = wp.build_report({"runs": [_run("bf", 401, _ts(18, 10), "FAILURE", 600, []), _run("rv", 402, _ts(18, 11), "SUCCESS", 60, [])]}, week_end=date(2026, 11, 22), roster=ROSTER)
        w, md = rep["week"], wp.render_markdown(rep)
        self._assert_vol(w["volume"])
        self.assertEqual((w["volume"]["pre_eval_failure"], w["volume"]["revalidated"], w["red_breakdown"]["total_reds"], w["red_breakdown"]["unclassified"]), (1, 1, 1, 1))
        self.assertEqual((w["developer_impact"]["false_reds"], w["developer_impact"]["false_red_share_pct"], w["developer_impact"]["false_red_prs"], w["developer_impact"]["false_red_wall_hours"]), (0, 0.0, 0, 0.0))
        self.assertTrue("Revalidated" in md and "Pre-eval failures" in md)

    def test_not_evaluated_precedence_and_concluded_only_per_case(self):
        runs = [
            _run("ne_dk", 410, _ts(18, 10), "FAILURE", 21600, [_t3("case-a", "fail")], eval_verdict=None, eval_outcome="not_evaluated"),
            _run("dk_t", 411, _ts(18, 11), "FAILURE", 21600, [_t3("case-b", "fail")], eval_verdict=None),
            _run("ok", 412, _ts(18, 12), "SUCCESS", 1800, [_t3("case-c", "pass")]),
        ]
        w = wp.build_report({"runs": runs}, week_end=date(2026, 11, 22), roster=ROSTER)["week"]
        self._assert_vol(w["volume"])
        self.assertEqual((w["volume"]["not_evaluated"], w["volume"]["pre_verdict_infra"]["deadline_kill"], w["red_breakdown"]["infra"]["not_evaluated"], w["red_breakdown"]["infra"]["deadline-kill"]), (1, 1, 1, 1))
        self.assertEqual([c["case"] for c in w["cases"]], ["case-c"])

    def test_red_with_graded_pass_and_ungraded_fixture_drift_is_unclassified(self):
        # A FAILURE run where one admitted case passed (so classify_run returns
        # VERDICT_RED, e.g. absolute rule tripped) and another was skipped for
        # fixture-drift must not be billed to infra / false_reds.
        runs = [
            _run("mix", 420, _ts(18, 12), "FAILURE", 1800, [
                _t3("case-a", "pass"),
                _task("case-b", [_rep("infra", "nothing to grade (fixture-drift:role-x: bad)")]),
            ]),
        ]
        w = wp.build_report({"runs": runs}, week_end=date(2026, 11, 22), roster=ROSTER)["week"]
        self._assert_vol(w["volume"])
        self.assertEqual((w["red_breakdown"]["unclassified"], w["red_breakdown"]["infra"]["total"], w["developer_impact"]["false_reds"]), (1, 0, 0))

    def test_per_case_partials_collapses_empty_week_and_cli(self):
        runs = [
            _run("c1", 301, _ts(18, 10), "SUCCESS", 1800, [
                _task("case-a", [_rep("pass", n=1), _rep("fail", "bad", 2), _rep("fail", "bad", 3)]),
                _task("case-b", [_rep("fail", "bad", 1), _rep("fail", "bad", 2), _rep("infra", "429", 3)]),
                _task("case-c", [_rep("fail", "bad", 1), _rep("infra", "429", 2), _rep("infra", "429", 3)]),
            ]),
            _run("c2", 302, _ts(18, 11), "FAILURE", 1800, [_t3("case-a", "fail"), _task("case-b", [_rep("pass", n=1), _rep("fail", "bad", 2), _rep("pass", n=3)])]),
        ]
        rep = wp.build_report({"runs": runs}, week_end=date(2026, 11, 22), roster=ROSTER)
        self._assert_vol(rep["week"]["volume"])
        by = {c["case"]: c for c in rep["week"]["cases"]}
        self.assertEqual([c["case"] for c in rep["week"]["cases"]], ["case-a", "case-b", "case-c"])
        self.assertEqual((by["case-a"]["failed_reps"], by["case-a"]["partial_failures"], by["case-a"]["collapses"]), (5, 1, 1))
        self.assertEqual((by["case-b"]["failed_reps"], by["case-b"]["partial_failures"], by["case-b"]["collapses"], by["case-b"]["infra_reps"]), (3, 1, 1, 1))
        self.assertEqual((by["case-c"]["partial_failures"], by["case-c"]["collapses"], by["case-c"]["infra_reps"]), (0, 0, 2))
        with tempfile.TemporaryDirectory() as tmp:
            dp, jo, mo = pathlib.Path(tmp) / "data.json", pathlib.Path(tmp) / "out.json", pathlib.Path(tmp) / "out.md"
            dp.write_text(json.dumps({"generated_at": "2026-11-22T01:00:00Z", "runs": []}))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(wp.main(["--data", str(dp)], roster=ROSTER), 0)
            self.assertIn("No full runs recorded in this week", buf.getvalue())
            self.assertEqual(wp.main(["--data", str(dp), "--week-end", "2026-11-22", "--json-out", str(jo), "--md-out", str(mo)], roster=ROSTER), 0)
            loaded = json.loads(jo.read_text())
            self.assertEqual((loaded["week"]["full_run_health"]["green_rate_pct"], loaded["week"]["developer_impact"]["false_red_share_pct"]), (None, None))
            self.assertIn("# Weekly Presubmit Full-Run Report", mo.read_text())

    def test_classify_run_uses_windowed_runs_and_shared_now(self):
        old_run = _run("ancient", 99, _ts(1, 12) - timedelta(days=30), "SUCCESS", 1800, [_t3("case-a", "pass")])
        cur_red = _run("r1", 501, _ts(18, 12), "FAILURE", 1800, [_t3("case-a", "fail")], head_sha="flaky1")
        later_green = _run("g1", 501, _ts(23, 12), "SUCCESS", 1800, [_t3("case-a", "pass")], head_sha="flaky1")
        seen = []
        orig = classify.classify_run
        def spy(raw, runs, **kw):
            seen.append((raw["build_id"], {r["build_id"] for r in runs}, kw.get("now")))
            return orig(raw, runs, **kw)
        with unittest.mock.patch.object(classify, "classify_run", side_effect=spy):
            rep = wp.build_report({"runs": [old_run, cur_red, later_green]}, week_end=date(2026, 11, 22), roster=ROSTER)
        self.assertEqual(len(seen), 1)
        self.assertNotIn("ancient", seen[0][1])
        self.assertEqual(seen[0][2], datetime(2026, 11, 22, 0, 0, tzinfo=UTC))
        self.assertEqual(rep["week"]["red_breakdown"]["confirmed_flakes"], 1)

    def test_ci_health_workflow_publishes_weekly_presubmit_beside_data_json(self):
        doc = yaml.safe_load(WORKFLOW.read_text())
        steps = doc["jobs"]["refresh-and-adjudicate"]["steps"]
        names = [s.get("name", "") for s in steps]
        step_name = "Render the weekly presubmit full-run report"
        self.assertIn(step_name, names)
        idx = names.index(step_name)
        step = steps[idx]
        self.assertEqual(step.get("if"), "steps.collect.outcome == 'success'")
        self.assertIs(step.get("continue-on-error"), True)
        timeout = step.get("timeout-minutes")
        self.assertTrue(isinstance(timeout, int) and not isinstance(timeout, bool) and 0 < timeout <= 3)
        self.assertFalse(step.get("env"))
        run_cmd = step.get("run", "")
        self.assertIn("scripts/eval_dashboard/weekly_presubmit.py", run_cmd)
        self.assertIn("--data work/data.json", run_cmd)
        self.assertIn(f"--json-out work/{wp.OUT_JSON_NAME}", run_cmd)
        self.assertIn(f"--md-out work/{wp.OUT_MD_NAME}", run_cmd)
        self.assertIn(f'gcloud storage cp --cache-control=no-cache work/{wp.OUT_JSON_NAME} work/{wp.OUT_MD_NAME} "$DASHBOARD_BUCKET/"', run_cmd)
        for forbidden in ("secrets.", "vars.", "GH_TOKEN", "GITHUB_TOKEN", "github.token", "CI_HEALTH_CHAT_TOKEN"):
            self.assertNotIn(forbidden, run_cmd)
        summary_idx = next(i for i, n in enumerate(names) if n.startswith("Post the weekly health summary"))
        fail_idx = names.index("Fail the run if the collect or the post failed")
        self.assertLess(summary_idx, idx)
        self.assertLess(idx, fail_idx)

if __name__ == "__main__":
    unittest.main()

"""grade_test_a.py: pass-criteria.md's rules on synthetic runs, checked against pass-criteria-review.md's numbers."""

import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import grade_test_a as G  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
NIGHT = ["2131000000000000001", "2131000000000000002"]


def make_run(l_fail, r_fail, l_sym=None, r_sym=None, n=25, **overrides):
    """A valid run: n live then n replayed repetitions, the first failures in each arm failing."""
    l_sym = l_fail if l_sym is None else l_sym
    r_sym = r_fail if r_sym is None else r_sym
    reps = []
    for arm, fails, syms, offset in ((G.ARM_LIVE, l_fail, l_sym, 0), (G.ARM_REPLAYED, r_fail, r_sym, n)):
        for i in range(1, n + 1):
            failed = i <= fails
            checks = ([G.SYMPTOM_CHECK] if i <= syms else ["another-check"]) if failed else []
            replayed = arm == G.ARM_REPLAYED
            reps.append(G.Rep(index=offset + i, arm=arm, outcome="fail" if failed else "pass", failed_checks=checks,
                              served_percent=55.0 if replayed else 0.0, served_requests=3 if replayed else 0,
                              served_from=[NIGHT[0]] if replayed else [],
                              front_door_served=True if replayed else None, card_worker_served=True if replayed else None))
    data = G.RunData(reps=reps, live_reps=n, seed_ready=True, seed_pods=1, seed_seeded=1, fetch_ok=True,
                     recording_night_builds=list(NIGHT))
    for key, value in overrides.items():
        setattr(data, key, value)
    return data


def rep(data, index):
    return next(r for r in data.reps if r.index == index)


class StatisticsTest(unittest.TestCase):
    def test_fisher_matches_the_review(self):
        # pass-criteria-review.md: recomputed for L/R = 12/6, 10/5, 8/4, 4/0 and 5/0 at 25 per arm.
        self.assertAlmostEqual(G.fisher_lower_p(6, 25, 12, 25), 0.070, places=3)
        self.assertAlmostEqual(G.fisher_lower_p(5, 25, 10, 25), 0.108, places=3)
        self.assertAlmostEqual(G.fisher_lower_p(4, 25, 8, 25), 0.160, places=3)
        self.assertAlmostEqual(G.fisher_lower_p(0, 25, 4, 25), 0.055, places=3)
        self.assertAlmostEqual(G.fisher_lower_p(0, 25, 5, 25), 0.025, places=3)

    def test_fisher_is_exact(self):
        # 2 vs 0 failures of 2 each: P(X <= 0) = C(2,0)C(2,2)/C(4,2) = 1/6.
        self.assertAlmostEqual(G.fisher_lower_p(0, 2, 2, 2), 1 / 6)
        self.assertEqual(G.fisher_lower_p(5, 25, 5, 25) > 0.5, True)

    def test_floor_is_five_at_25_and_moves_to_four_or_six(self):
        self.assertEqual(G.live_floor(25, 25), 5)
        self.assertEqual(G.live_floor(20, 20), 5)
        self.assertEqual(G.live_floor(20, 30), 6)
        self.assertEqual(G.live_floor(25, 20), 4)
        self.assertEqual(G.live_floor(30, 25), 4)

    def test_katz_without_and_with_the_continuity_correction(self):
        rr, lower = G.katz(12, 25, 12, 25)
        self.assertAlmostEqual(rr, 1.0)
        self.assertAlmostEqual(lower, math.exp(-1.645 * math.sqrt(2 * (1 / 12 - 1 / 25))))
        # R = 0: 0.5 on every cell, so R = 0.5 of 26 and L = 5.5 of 26.
        rr, lower = G.katz(0, 25, 5, 25)
        self.assertAlmostEqual(rr, 0.5 / 5.5)
        self.assertAlmostEqual(lower, math.exp(math.log(0.5 / 5.5) - 1.645 * math.sqrt(1 / 0.5 - 1 / 26 + 1 / 5.5 - 1 / 26)))

    def test_wilson(self):
        lo, hi = G.wilson(12, 25)
        self.assertAlmostEqual(lo, 0.3003, places=4)
        self.assertAlmostEqual(hi, 0.6650, places=4)
        self.assertEqual(G.wilson(0, 25)[0], 0.0)

    def test_gate_odds_and_triples(self):
        odds = G.gate_odds(0.5)
        self.assertAlmostEqual(odds["all_three"], 0.125)
        self.assertAlmostEqual(odds["two_of_three"], 0.5)
        self.assertAlmostEqual(G.triple_trip_rate([True, True, False, False, False]), 1 / 3)
        self.assertIsNone(G.triple_trip_rate([True, False]))


class OperatingCharacteristicsTest(unittest.TestCase):
    """The rules' odds at 25 per arm, by exact enumeration of both arms' binomials."""

    @staticmethod
    def odds(live_rate, replayed_rate, n=25):
        def binom(k, p):
            return math.comb(n, k) * p ** k * (1 - p) ** (n - k)

        passes = fails = 0.0
        for l in range(n + 1):
            for r in range(n + 1):
                weight = binom(l, live_rate) * binom(r, replayed_rate)
                word = G.count_verdict(r, n, l, n)["outcome"]
                passes += weight * (word == G.OUTCOME_PASS)
                fails += weight * (word == G.OUTCOME_FAIL)
        return passes, fails

    def test_fail_rule_matches_the_power_table(self):
        # pass-criteria.md, "Power": false fail 0.027-0.048 with no difference;
        # P(run fails) 0.73 at 0.67 -> 0.33, 0.88 at 0.6 -> 0.2, 0.80 at 0.5 -> 0.17, 0.77 at 0.33 -> 0.1.
        self.assertAlmostEqual(self.odds(0.67, 0.67)[1], 0.027, places=3)
        self.assertAlmostEqual(self.odds(0.33, 0.33)[1], 0.048, places=3)
        self.assertAlmostEqual(self.odds(0.67, 0.33)[1], 0.73, places=2)
        self.assertAlmostEqual(self.odds(0.6, 0.2)[1], 0.88, places=2)
        self.assertAlmostEqual(self.odds(0.5, 0.17)[1], 0.80, places=2)
        self.assertAlmostEqual(self.odds(0.33, 0.1)[1], 0.77, places=2)

    def test_pass_rule_as_written(self):
        # The review quotes 96% / 81% / 51% passes with no difference and 7% under a
        # halving. The rule exactly as pass-criteria.md writes it (correction only when
        # R or L is 0), with a fail taking precedence where both rules hold (live 22-25
        # failures), gives 94.2% / 76.3% / 52.5% / 5.2% by exact enumeration; the
        # review's figures are not reproduced to the percent (README, "Open questions").
        self.assertAlmostEqual(self.odds(0.67, 0.67)[0], 0.942, places=3)
        self.assertAlmostEqual(self.odds(0.5, 0.5)[0], 0.763, places=3)
        self.assertAlmostEqual(self.odds(0.33, 0.33)[0], 0.525, places=3)
        self.assertAlmostEqual(self.odds(0.67, 0.33)[0], 0.052, places=3)


class OutcomeTest(unittest.TestCase):
    def test_pass(self):
        result = G.grade(make_run(12, 12))
        self.assertEqual(result["outcome"], G.OUTCOME_PASS, result["reasons"])
        self.assertGreaterEqual(result["counts"][G.COUNT_ALL]["katz_lower"], 0.5)

    def test_observed_halving_is_inconclusive_never_a_pass(self):
        result = G.grade(make_run(12, 6))
        self.assertEqual(result["outcome"], G.OUTCOME_INCONCLUSIVE, result["reasons"])
        for name in (G.COUNT_ALL, G.COUNT_SYMPTOM):
            count = result["counts"][name]
            self.assertAlmostEqual(count["fisher_p"], 0.070, places=3)
            self.assertAlmostEqual(count["rr"], 0.5)
            self.assertFalse(count["ratio_rule"])
            self.assertEqual(count["outcome"], G.OUTCOME_INCONCLUSIVE)

    def test_fail_by_fisher(self):
        result = G.grade(make_run(15, 3))
        self.assertEqual(result["outcome"], G.OUTCOME_FAIL)
        self.assertLess(result["counts"][G.COUNT_ALL]["fisher_p"], 0.05)

    def test_fail_by_the_ratio_rule_alone(self):
        result = G.grade(make_run(8, 3))
        count = result["counts"][G.COUNT_ALL]
        self.assertGreaterEqual(count["fisher_p"], 0.05)
        self.assertTrue(count["ratio_rule"])
        self.assertEqual(result["outcome"], G.OUTCOME_FAIL)

    def test_symptom_count_fails_where_all_failures_pass(self):
        # Failures other than the symptom make up the replayed count; the symptom count catches it.
        result = G.grade(make_run(12, 12, l_sym=12, r_sym=2))
        self.assertEqual(result["counts"][G.COUNT_ALL]["outcome"], G.OUTCOME_PASS)
        self.assertEqual(result["counts"][G.COUNT_SYMPTOM]["outcome"], G.OUTCOME_FAIL)
        self.assertEqual(result["outcome"], G.OUTCOME_FAIL)

    def test_live_floor_makes_it_inconclusive(self):
        # L = 4 < 5: the ratio rule alone would fail it, but the seed did not express.
        result = G.grade(make_run(4, 1))
        self.assertTrue(result["counts"][G.COUNT_ALL]["ratio_rule"])
        self.assertEqual(result["live_floor"], 5)
        self.assertEqual(result["outcome"], G.OUTCOME_INCONCLUSIVE)

    def test_live_floor_on_symptom_failures(self):
        result = G.grade(make_run(12, 12, l_sym=4, r_sym=4))
        self.assertEqual(result["outcome"], G.OUTCOME_INCONCLUSIVE)

    def test_floor_follows_the_actual_scored_counts(self):
        data = make_run(12, 12)
        for i in (21, 22, 23, 24):  # four live passes left out as infra: nL = 21
            rep(data, i).outcome, rep(data, i).reason = "infra", "token mint failed"
        for i in (47, 48):
            rep(data, i).outcome, rep(data, i).reason = "infra", "429"
        result = G.grade(data)
        self.assertEqual(result["counts"][G.COUNT_ALL]["live"], [12, 21])
        self.assertEqual(result["live_floor"], G.live_floor(23, 21))
        self.assertEqual(result["outcome"], G.OUTCOME_PASS, result["reasons"])


class ExclusionAndValidityTest(unittest.TestCase):
    def assertInvalid(self, data, fragment):
        result = G.grade(data)
        self.assertEqual(result["outcome"], G.OUTCOME_INVALID)
        self.assertTrue(any(fragment in r for r in result["reasons"]), result["reasons"])

    def test_timeout_is_a_failure_not_an_exclusion(self):
        data = make_run(12, 12)
        rep(data, 20).outcome, rep(data, 20).reason = "infra", "the turn timed out after 900s"
        result = G.grade(data)
        row = next(r for r in result["reps"] if r["index"] == 20)
        self.assertEqual((row["counted"], row["timed_out"], row["symptom"]), ("fail", True, True))
        self.assertEqual(result["counts"][G.COUNT_ALL]["live"], [13, 25])

    def test_blocked_and_errored_checks_are_exclusions(self):
        data = make_run(12, 12)
        rep(data, 25).outcome = "blocked"
        rep(data, 50).failed_checks, rep(data, 50).errored_checks = [], ["ledger-issue"]
        rep(data, 50).outcome = "fail"
        result = G.grade(data)
        self.assertEqual(result["arms"][G.ARM_LIVE]["excluded"][0][0], 25)
        self.assertIn(G.EXCLUSION_CHECK_DID_NOT_RUN, result["arms"][G.ARM_REPLAYED]["excluded"][0][1])
        self.assertEqual(result["outcome"], G.OUTCOME_PASS)

    def test_unseeded_replayed_rep_is_left_out(self):
        data = make_run(12, 12)
        rep(data, 26).card_worker_served = False
        rep(data, 27).front_door_served = None
        result = G.grade(data)
        self.assertEqual([i for i, _ in result["arms"][G.ARM_REPLAYED]["excluded"]], [26, 27])
        self.assertEqual(result["counts"][G.COUNT_ALL]["replayed"], [10, 23])

    def test_more_than_four_excluded(self):
        data = make_run(12, 12)
        for i in range(21, 26):
            rep(data, i).outcome = "infra"
        for i in range(46, 51):
            rep(data, i).outcome = "infra"
        self.assertInvalid(data, "more than 4")

    def test_exclusion_counts_differ_by_more_than_two(self):
        data = make_run(12, 12)
        for i in (47, 48, 49):
            rep(data, i).outcome = "not_applicable"
        self.assertInvalid(data, "differ by 3")

    def test_live_arm_served(self):
        data = make_run(12, 12)
        rep(data, 3).served_percent, rep(data, 3).served_requests = 12.5, 1
        self.assertInvalid(data, "live repetitions served")

    def test_median_served_share(self):
        data = make_run(12, 12)
        for r in data.reps:
            if r.arm == G.ARM_REPLAYED:
                r.served_percent = 30.0
        self.assertInvalid(data, "median served share")

    def test_seed_fetch_lease_install_window_and_hash(self):
        self.assertInvalid(make_run(12, 12, seed_seeded=0), "seed did not reach")
        self.assertInvalid(make_run(12, 12, seed_ready=False), "seed did not reach")
        self.assertInvalid(make_run(12, 12, fetch_ok=False), "cache fetch failed")
        self.assertInvalid(make_run(12, 12, lease_lost=True), "lease was lost")
        self.assertInvalid(make_run(12, 12, agent_pod_changes=["platform-agent-0 restarts changed: 0 -> 1"]),
                           "install changed")
        self.assertInvalid(make_run(12, 12, fetch_in_window=False), "fetch deadline")
        self.assertInvalid(make_run(12, 12, criteria_sha256="0" * 64), "not the locked")

    def test_answers_from_another_night(self):
        data = make_run(12, 12)
        rep(data, 30).served_from = ["2132999999999999999"]
        self.assertInvalid(data, "outside the recording night")

    def test_nothing_served(self):
        data = make_run(12, 12)
        for r in data.reps:
            if r.arm == G.ARM_REPLAYED:
                r.served_requests = 0
        self.assertInvalid(data, "no replayed repetition was served")

    def test_wrong_repetition_count(self):
        self.assertInvalid(make_run(12, 12, n=24), "not the fixed 25")

    def test_render_has_the_table_and_the_word(self):
        text = G.render(G.grade(make_run(12, 6)))
        self.assertIn("INCONCLUSIVE", text)
        self.assertIn("independence assumed", text)
        self.assertIn("| all failures | 12/25", text)


class LoadRunTest(unittest.TestCase):
    """load_run over a run directory laid out as run_test_a.sh leaves it."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)

    def write(self, rel, content):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content if isinstance(content, str) else json.dumps(content))
        return path

    def test_reads_every_input(self):
        reps, runs, lines = [], [], []
        for i in range(1, 51):
            failed = i <= 12 or 26 <= i <= 37
            run_dir = os.path.join(self.root, "runs", str(i))
            report = [{"name": G.SYMPTOM_CHECK, "status": "fail" if failed else "pass"}]
            self.write(os.path.join("runs", str(i), "results.json"), {"verification_report": report})
            reps.append({"index": i, "outcome": "fail" if failed else "pass", "reason": "", "run_dir": run_dir})
            replayed = i > 25
            runs.append({"rep": i, "served_token_percent": 60.0 if replayed else 0.0,
                         "served_requests": 3 if replayed else 0, "served_from": [NIGHT[0]] if replayed else []})
            if replayed:
                for agent, ts in (("default;session", i), ("platform;card", i + 0.5)):
                    lines.append({"event": "replay_shadow_request", "mode": "replay", "ts": ts, "served": True,
                                  "eval_run": f"devops-bench-0a/{G.CASE_ID}/{i}", "eval_agent": agent, "roles": ["user"]})
        self.write("artifacts/case-agent-kanban-smoke.json", {"case": G.CASE_ID, "reps": reps})
        self.write("artifacts/replay-lane-arms.json", {"live_reps": 25, "replayed_from": 1.0, "cases": [G.CASE_ID]})
        self.write("report/verdicts.json", {"cases": {G.CASE_ID: {"lane": {"runs": runs}}}})
        keep = os.path.join(self.root, "keep")
        self.write("keep/pods/litellm-replay-0/logs/0001.jsonl", "\n".join(json.dumps(l) for l in lines) + "\n")
        self.write("logs/ci-eval-pr.log", "\n".join([
            'some text {"event": "fetch", "downloaded": 40, "builds": 2}',
            '{"event": "seed_ready", "files": 40, "bytes": 1000}',
            '{"event": "seed_once", "pods": 1, "seeded": 1, "errors": 0}']) + "\n")
        pods = [{"name": "platform-agent-0", "uid": "u1", "restarts": 0, "images": ["a"]}]
        self.write("pods-before.json", pods)
        self.write("pods-after.json", pods)
        self.write("run-meta.json", {"build_id": "5216testa-1", "lease_lost": False, "pods_before": "pods-before.json",
                                     "pods_after": "pods-after.json", "eval_started_before_deadline": True})
        night = self.write("newest-night.json", {"builds": NIGHT, "commit_builds": {G.RECORDING_COMMIT: NIGHT}})
        criteria = os.path.join(HERE, G.CRITERIA_FILE)
        data = G.load_run(self.root, keep, night, criteria)
        self.assertEqual(len(data.reps), 50)
        self.assertEqual((rep(data, 26).front_door_served, rep(data, 26).card_worker_served), (True, True))
        result = G.grade(data)
        self.assertEqual(result["outcome"], G.OUTCOME_PASS, result["reasons"])
        self.assertEqual(result["counts"][G.COUNT_SYMPTOM]["live"], [12, 25])

    def test_pod_restart_is_a_change(self):
        before = [{"name": "platform-agent-0", "uid": "u1", "restarts": 0, "images": ["a"]}]
        after = [{"name": "platform-agent-0", "uid": "u1", "restarts": 1, "images": ["a"]}]
        self.assertEqual(len(G.pod_changes(before, after)), 1)
        self.assertEqual(G.pod_changes(before, before), [])
        self.assertTrue(G.pod_changes(None, before))


class LockedCriteriaTest(unittest.TestCase):
    def test_the_copy_beside_the_grader_is_the_locked_file(self):
        with open(os.path.join(HERE, G.CRITERIA_FILE), "rb") as fh:
            self.assertEqual(hashlib.sha256(fh.read()).hexdigest(), G.CRITERIA_SHA256)
        with open(os.path.join(HERE, "pass-criteria.lock"), encoding="utf-8") as fh:
            self.assertIn(G.CRITERIA_SHA256, fh.read())


if __name__ == "__main__":
    unittest.main()

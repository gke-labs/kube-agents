"""Tests for delegate_client's rotation cursor and round gate."""

import unittest

import delegate_client as dc


class MemStore:
    def __init__(self, state=None):
        self.state = state
        self.saves = 0

    def load(self):
        if self.state is None:
            return {}
        return self.state

    def save(self, state):
        self.state = state
        self.saves += 1
        return True


def clusters(n):
    return [(f"p{i:04d}", "us-central1", "c") for i in range(n)]


DAY = 86400.0


class SweepPlanTest(unittest.TestCase):
    def test_never_checked_go_first_least_recently_checked_next(self):
        cs = clusters(5)
        store = MemStore()
        dc.record_checks([(cs[0], "completed"), (cs[1], "completed")], store, now=10)
        dc.record_checks([(cs[2], "failed")], store, now=20)
        plan = dc.sweep_plan(cs, 1, 10, store, now=30)
        self.assertEqual(plan, [[cs[3], cs[4], cs[0], cs[1], cs[2]]])

    def test_split_into_at_most_rounds_of_at_most_width(self):
        cs = clusters(25)
        plan = dc.sweep_plan(cs, 2, 10, MemStore(), now=1)
        self.assertEqual([len(r) for r in plan], [10, 10])
        plan = dc.sweep_plan(cs, 5, 10, MemStore(), now=1)
        self.assertEqual([len(r) for r in plan], [10, 10, 5])

    def test_duplicates_are_dropped(self):
        cs = clusters(3)
        plan = dc.sweep_plan(cs + [cs[0], cs[1]], 1, 10, MemStore(), now=1)
        self.assertEqual(sorted(plan[0]), sorted(cs))

    def test_a_missing_or_malformed_record_means_never_checked(self):
        cs = clusters(4)
        for bad in [None, {"v": 99}, {"checked": "nope"}, {"checked": {"x/y/z": "later"}}, ["a"]]:
            store = MemStore(bad)
            plan = dc.sweep_plan(cs, 1, 10, store, now=1)
            self.assertEqual(sorted(plan[0]), sorted(cs), bad)

    def test_only_completed_or_failed_are_stamped(self):
        cs = clusters(4)
        store = MemStore()
        dc.record_checks([(cs[0], "completed"), (cs[1], "failed"), (cs[2], "refused"), (cs[3], "unreported")], store, now=50)
        checked = store.state["checked"]
        self.assertIn(dc.cluster_key(cs[0]), checked)
        self.assertIn(dc.cluster_key(cs[1]), checked)
        self.assertNotIn(dc.cluster_key(cs[2]), checked)
        self.assertNotIn(dc.cluster_key(cs[3]), checked)

    def test_clusters_unseen_for_the_prune_age_are_dropped(self):
        cs = clusters(3)
        store = MemStore()
        dc.sweep_plan(cs, 1, 10, store, now=0)
        dc.record_checks([(c, "completed") for c in cs], store, now=0)
        # cs[2] leaves scope; the others keep being listed.
        dc.sweep_plan(cs[:2], 1, 10, store, now=dc.PRUNE_AFTER_S + 1)
        self.assertNotIn(dc.cluster_key(cs[2]), store.state["checked"])
        self.assertIn(dc.cluster_key(cs[0]), store.state["checked"])

    def test_a_cluster_outside_this_window_keeps_its_stamp(self):
        cs = clusters(6)
        store = MemStore()
        dc.sweep_plan(cs, 1, 10, store, now=0)
        dc.record_checks([(c, "completed") for c in cs], store, now=0)
        # A window listing only half: the other half's stamps stay.
        dc.sweep_plan(cs[:3], 1, 10, store, now=DAY)
        for c in cs:
            self.assertIn(dc.cluster_key(c), store.state["checked"])

    def test_no_cluster_is_skipped_two_runs_running(self):
        # 250 clusters, 16 rounds of 10 a day: each run covers 160, so least
        # recently checked first means no cluster waits two runs. Day 3's run
        # stops early at the reserve (5 rounds), and day 6's second round is
        # refused: what they leave goes first next run.
        cs = clusters(250)
        store = MemStore()
        last_checked = {}
        for day in range(1, 15):
            now = day * DAY
            plan = dc.sweep_plan(cs, 16, 10, store, now=now)
            if day == 3:
                plan = plan[:5]
            results = []
            for i, rnd in enumerate(plan):
                state = "refused" if (day == 6 and i == 1) else "completed"
                results += [(c, state) for c in rnd]
            dc.record_checks(results, store, now=now)
            checked_today = {c for c, s in results if s in ("completed", "failed")}
            for c in checked_today:
                last_checked[c] = day
            if day >= 3:
                # What the early stop or the refusal left goes first next
                # run, so nothing is unchecked across two full runs.
                full = [d for d in (day - 1, day) if d not in (3, 6)]
                if len(full) == 2:
                    for c in cs:
                        self.assertGreaterEqual(last_checked.get(c, 0), day - 1, (c, day))


class FailingStore(MemStore):
    def save(self, state):
        return False


class RecordChecksResultTest(unittest.TestCase):
    def test_record_checks_says_whether_the_record_was_saved(self):
        cs = clusters(2)
        self.assertTrue(dc.record_checks([(cs[0], "completed")], MemStore(), now=1))
        self.assertFalse(dc.record_checks([(cs[0], "completed")], FailingStore(), now=1))


class RoundGateTest(unittest.TestCase):
    def test_before_any_round_the_floor_and_tail_count(self):
        g = dc.RoundGate(14900, started=0)
        reserve = dc.RoundGate.reserve(14900)
        self.assertEqual(reserve, 2235)
        # elapsed + 660 + 300 <= 14900 - 2235
        self.assertTrue(g.may_start(now=14900 - 2235 - 960))
        self.assertFalse(g.may_start(now=14900 - 2235 - 960 + 1))

    def test_the_slowest_round_counts_once_it_is_over_the_floor(self):
        g = dc.RoundGate(14900, started=0)
        g.round_done(900)
        g.round_done(700)
        self.assertTrue(g.may_start(now=14900 - 2235 - 1200))
        self.assertFalse(g.may_start(now=14900 - 2235 - 1200 + 1))

    def test_the_reserve_is_capped_at_half_like_the_workers(self):
        self.assertEqual(dc.RoundGate.reserve(200), 100)
        self.assertEqual(dc.RoundGate.reserve(600), 120)
        g = dc.RoundGate(200, started=0)
        self.assertFalse(g.may_start(now=0))




class UncheckedTest(unittest.TestCase):
    def test_every_listed_cluster_without_a_check_is_named(self):
        cs = clusters(6)
        results = [(cs[0], "completed"), (cs[1], "failed"), (cs[2], "refused"), (cs[3], "unreported")]
        # cs[4] and cs[5] were never started (past the rounds or the gate).
        self.assertEqual(dc.unchecked(cs + [cs[0]], results), [cs[2], cs[3], cs[4], cs[5]])


class PruneTiedToTheWindowTest(unittest.TestCase):
    def test_a_cluster_is_kept_until_its_next_listing_is_due(self):
        # 40,000 clusters in windows of 1,024: a cluster is listed every
        # 40 days, so it is kept for 2 x 40 = 80 days, not 30.
        listed = clusters(1024)
        gone = ("gone", "us-central1", "c")
        store = MemStore()
        dc.sweep_plan(listed + [gone], 1, 10, store, total=40000, now=0)
        dc.record_checks([(gone, "completed")], store, now=0)
        dc.sweep_plan(listed, 1, 10, store, total=40000, now=60 * DAY)
        self.assertIn(dc.cluster_key(gone), store.state["checked"])
        dc.sweep_plan(listed, 1, 10, store, total=40000, now=81 * DAY)
        self.assertNotIn(dc.cluster_key(gone), store.state["checked"])

    def test_a_cluster_outside_the_window_for_a_turn_keeps_its_stamp(self):
        # 3,000 clusters in windows of 1,024: a cluster is out of the window
        # for up to three days between listings, and is neither pruned in that
        # time nor stamped afresh when it comes back.
        window_a = clusters(1024)
        rotating = ("p-rot", "us-central1", "c")
        store = MemStore()
        dc.sweep_plan(window_a + [rotating], 1, 10, store, total=3000, now=0)
        dc.record_checks([(rotating, "completed")], store, now=0)
        for day in (1, 2, 3):
            dc.sweep_plan(window_a, 1, 10, store, total=3000, now=day * DAY)
            self.assertEqual(store.state["checked"].get(dc.cluster_key(rotating)), 0.0, day)
        plan = dc.sweep_plan(window_a + [rotating], 200, 10, store, total=3000, now=4 * DAY)
        self.assertEqual(store.state["checked"].get(dc.cluster_key(rotating)), 0.0)
        # Its old stamp sorts it after the never-checked clusters, not first.
        self.assertEqual(plan[-1][-1], rotating)


class RoundGateWavesTest(unittest.TestCase):
    """A round's children share the install's unattended slots, so a round of
    16 on a default install (3 slots) runs in ceil(16 / 3) = 6 waves, not one.
    The gate never assumes a round runs width-wide: rounds are timed as they
    ran. Only the first, untimed round starts on one wave's floor, because an
    overrun there is safe (the worker's reserve ends it, and what's in flight
    is reported "not checked")."""

    def test_the_first_round_starts_when_one_wave_fits(self):
        # A short bound: one 660 s wave and the tail fit, six waves don't. The
        # round starts, rather than checking nothing.
        g = dc.RoundGate(2000, started=0)
        self.assertTrue(g.may_start(now=0))
        self.assertGreater(6 * 660 + 300, 2000 - dc.RoundGate.reserve(2000))

    def test_a_round_run_in_waves_is_timed_as_it_ran(self):
        # Once a round is timed, its measured length is the estimate, waves
        # and all.
        g = dc.RoundGate(14900, started=0)
        g.round_done(6 * 640)
        limit = 14900 - dc.RoundGate.reserve(14900)
        self.assertTrue(g.may_start(now=limit - (6 * 640 + 300)))
        self.assertFalse(g.may_start(now=limit - (6 * 640 + 300) + 1))

    @staticmethod
    def rounds_run(child_s, width, parallel, ceiling=16, deadline_s=14900):
        """Rounds a parent starts before the gate stops it, each round's children
        taking child_s in waves of parallel."""
        g = dc.RoundGate(deadline_s, started=0)
        round_s = -(-width // parallel) * child_s
        now, rounds = 0.0, 0
        while rounds < ceiling and g.may_start(now=now):
            g.round_done(round_s)
            now += round_s
            rounds += 1
        return rounds

    def test_the_worst_case_is_every_child_taking_its_whole_budget(self):
        # Derived: B = 14900 s, 3 slots, every child taking its whole 660 s
        # (the 600 s child deadline and about 60 s). A round of 16 takes 6 x 660
        # = 3960 s, so rounds start at 0, 3960 and 7920 s, and a fourth would
        # end past the reserve: 48 clusters. The worst case, not the expected
        # figure.
        self.assertEqual(self.rounds_run(660, 16, 3), 3)

    def test_measured_rounds_govern_after_the_first(self):
        # Expected on a default install (3 slots), at per-child read times
        # r = 14, 43 and 120 s plus a per-child overhead of 18.5 s (Job to
        # script start and script end to pod gone): a round of 16 is 6 waves,
        # so 195, 369 and 831 s. The
        # floor is one wave (660 s), a minimum under the estimate, so the first
        # two reach the 16-round ceiling (256 clusters) and r = 120 s reaches 14
        # rounds (224). Width 10 (4 waves) reaches the ceiling, 160, at all three.
        for r, rounds16 in ((14, 16), (43, 16), (120, 14)):
            child = r + 18.5
            self.assertEqual(self.rounds_run(child, 16, 3), rounds16, r)
            self.assertEqual(self.rounds_run(child, 10, 3), 16, r)


if __name__ == "__main__":
    unittest.main()

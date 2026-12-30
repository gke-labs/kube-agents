"""Tests for delegate_client's rotation cursor and round gate."""

import unittest
from unittest import mock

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


    def test_a_reserve_under_the_tail_counts_the_shortfall(self):
        # 1200 s: the reserve is 180 s, under the 300 s tail. A first round
        # that overruns into the reserve would leave the tail 120 s short, so
        # the gate counts the shortfall: 660 + 300 + 120 > 1200 - 180.
        self.assertEqual(dc.RoundGate.reserve(1200), 180)
        self.assertFalse(dc.RoundGate(1200, started=0).may_start(now=0))
        # 2000 s and up: the reserve covers the tail, so nothing changes.
        for deadline in (2000, 3000, 14900):
            limit = deadline - dc.RoundGate.reserve(deadline)
            g = dc.RoundGate(deadline, started=0)
            self.assertTrue(g.may_start(now=limit - 960), deadline)
            self.assertFalse(g.may_start(now=limit - 960 + 1), deadline)

    def test_a_negative_elapsed_reads_as_zero(self):
        # The estimate fits with 1 s to spare under elapsed 0 only if elapsed
        # went negative: a clock before started is elapsed 0.
        g = dc.RoundGate(14900, started=5000)
        g.round_done(14900 - 2235 - 300 + 1)
        self.assertFalse(g.may_start(now=5000))
        self.assertFalse(g.may_start(now=4990))

    def test_elapsed_is_on_the_monotonic_clock(self):
        with mock.patch.object(dc.time, "monotonic", return_value=100.0), \
                mock.patch.object(dc.time, "time", return_value=1e9):
            g = dc.RoundGate(14900)
            self.assertEqual(g.started, 100.0)
            self.assertTrue(g.may_start())


class StampStatesTest(unittest.TestCase):
    def test_a_caller_can_stamp_completed_alone(self):
        store = MemStore()
        a, b = ("p0001", "us-central1", "c"), ("p0002", "us-central1", "c")
        self.assertTrue(dc.record_checks([(a, "completed"), (b, "failed")], store, now=100.0, stamp=("completed",)))
        rec = store.load()
        self.assertIn(dc.cluster_key(a), rec["checked"])
        self.assertNotIn(dc.cluster_key(b), rec["checked"])

    def test_the_default_stamps_completed_and_failed(self):
        store = MemStore()
        a, b = ("p0001", "us-central1", "c"), ("p0002", "us-central1", "c")
        dc.record_checks([(a, "completed"), (b, "failed")], store, now=100.0)
        self.assertEqual(set(store.load()["checked"]), {dc.cluster_key(a), dc.cluster_key(b)})


class RecordChecksSeenTest(unittest.TestCase):
    def test_record_checks_refreshes_seen_for_a_checked_cluster(self):
        # sweep_plan's save can be lost; record_checks then still marks the
        # cluster it checked as seen this run, so it isn't pruned a day later.
        k = ("p0001", "us-central1", "c")
        store = MemStore({"v": 1, "checked": {}, "seen": {dc.cluster_key(k): 0.0}})
        day = 86400.0
        self.assertTrue(dc.record_checks([(k, "completed")], store, now=30 * day))
        self.assertEqual(store.load()["seen"][dc.cluster_key(k)], 30 * day)
        dc.sweep_plan([], 1, 1, store, now=31 * day)
        self.assertIn(dc.cluster_key(k), store.load()["checked"])


class UncheckedTest(unittest.TestCase):
    def test_every_listed_cluster_without_a_check_is_named(self):
        cs = clusters(6)
        results = [(cs[0], "completed"), (cs[1], "failed"), (cs[2], "refused"), (cs[3], "unreported")]
        # cs[4] and cs[5] were never started (past the rounds or the gate).
        self.assertEqual(dc.unchecked(cs + [cs[0]], results), [cs[1], cs[2], cs[3], cs[4], cs[5]])

    def test_a_failed_child_is_stamped_and_still_named(self):
        # A failed end can be a check that failed or a child that never
        # started: the socket doesn't tell them apart. It is stamped, so an
        # always-failing cluster doesn't hold the front of the queue, and it is
        # named, so it is never counted as checked silently.
        cs = clusters(2)
        store = MemStore()
        results = [(cs[0], "completed"), (cs[1], "failed")]
        dc.record_checks(results, store, now=5)
        self.assertEqual(store.state["checked"][dc.cluster_key(cs[1])], 5)
        self.assertEqual(dc.unchecked(cs, results), [cs[1]])

    def test_a_completed_child_is_not_named(self):
        cs = clusters(1)
        self.assertEqual(dc.unchecked(cs, [(cs[0], "completed")]), [])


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
        # Assumed inputs, not measurements: a default install's 3 slots, and
        # assumed per-child times of 35, 65 and 140 s, end to end. A round of 16
        # is 6 waves, so 210, 390 and 840 s. The floor is one wave (660 s), a
        # minimum under the estimate, so the first two reach the 16-round
        # ceiling (256 clusters) and 140 s reaches 14 rounds (224). Width 10
        # (4 waves) reaches the ceiling, 160, at all three.
        for child, rounds16 in ((35, 16), (65, 16), (140, 14)):
            self.assertEqual(self.rounds_run(child, 16, 3), rounds16, child)
            self.assertEqual(self.rounds_run(child, 10, 3), 16, child)


class RaisingLoadStore(MemStore):
    """A store whose next load raises, then reads normally."""

    def __init__(self, state=None, fails=1):
        super().__init__(state)
        self.fails = fails

    def load(self):
        if self.fails:
            self.fails -= 1
            raise OSError("unreadable")
        return super().load()


class RaisingSaveStore(MemStore):
    def __init__(self, state=None, exc=RuntimeError):
        super().__init__(state)
        self.exc = exc

    def save(self, state):
        raise self.exc("no space")


class ReturnsStore(MemStore):
    def __init__(self, value):
        super().__init__()
        self.value = value

    def save(self, state):
        self.state = state
        return self.value


class MalformedRecordTest(unittest.TestCase):
    """Nothing malformed raises, and a bad stamp reads as absent."""

    NOW = 10 * DAY

    def plan_order(self, record, cs):
        plan = dc.sweep_plan(cs, 1, 10, MemStore(record), now=self.NOW)
        return plan[0]

    def test_a_bad_checked_stamp_reads_as_never_checked(self):
        # cs[0] has a good stamp; cs[1] a bad one, which reads as never
        # checked and so sorts first, ahead of cs[0].
        cs = clusters(2)
        k0, k1 = dc.cluster_key(cs[0]), dc.cluster_key(cs[1])
        for bad in [10 ** 400, float("nan"), float("inf"), float("-inf"), -1, self.NOW + 2 * DAY,
                    True, "later", None, [1]]:
            record = {"v": 1, "checked": {k0: self.NOW - DAY, k1: bad}}
            self.assertEqual(self.plan_order(record, cs), [cs[1], cs[0]], repr(bad))

    def test_a_stamp_up_to_a_day_ahead_is_kept(self):
        cs = clusters(2)
        record = {"v": 1, "checked": {dc.cluster_key(cs[0]): self.NOW + DAY - 1}}
        self.assertEqual(self.plan_order(record, cs), [cs[1], cs[0]])

    def test_record_checks_survives_bad_stamps(self):
        cs = clusters(2)
        k1 = dc.cluster_key(cs[1])
        for bad in [10 ** 400, float("nan"), float("inf"), True, "x"]:
            store = MemStore({"v": 1, "checked": {k1: bad}, "seen": {k1: bad}})
            self.assertTrue(dc.record_checks([(cs[0], "completed")], store, now=self.NOW), repr(bad))
            self.assertNotIn(k1, store.state["checked"], repr(bad))

    def test_a_bad_seen_stamp_is_refreshed_when_listed(self):
        cs = clusters(1)
        k = dc.cluster_key(cs[0])
        for bad in [float("inf"), float("nan"), 10 ** 400, self.NOW + 2 * DAY]:
            store = MemStore({"v": 1, "checked": {k: 1.0}, "seen": {k: bad}})
            dc.sweep_plan(cs, 1, 10, store, now=self.NOW)
            self.assertEqual(store.state["seen"][k], self.NOW, repr(bad))

    def test_a_bad_seen_stamp_does_not_keep_a_cluster_forever(self):
        # Unlisted with a bad seen stamp: its prune clock starts now, and it
        # is dropped once unlisted for the prune age.
        cs = clusters(2)
        gone = dc.cluster_key(cs[1])
        store = MemStore({"v": 1, "checked": {gone: 1.0}, "seen": {gone: float("inf")}})
        dc.sweep_plan(cs[:1], 1, 10, store, now=self.NOW)
        self.assertIn(gone, store.state["checked"])
        dc.sweep_plan(cs[:1], 1, 10, store, now=self.NOW + dc.PRUNE_AFTER_S + 1)
        self.assertNotIn(gone, store.state["checked"])
        self.assertNotIn(gone, store.state["seen"])

    def test_the_version_must_be_the_int_one(self):
        cs = clusters(2)
        k0 = dc.cluster_key(cs[0])
        self.assertEqual(self.plan_order({"v": 1, "checked": {k0: 5.0}}, cs), [cs[1], cs[0]])
        for v in [True, 1.0, 2, "1", None]:
            self.assertEqual(self.plan_order({"v": v, "checked": {k0: 5.0}}, cs), [cs[0], cs[1]], repr(v))
        self.assertEqual(self.plan_order({"checked": {k0: 5.0}}, cs), [cs[0], cs[1]])

    def test_a_field_that_is_not_a_dict_reads_as_empty(self):
        cs = clusters(2)
        for bad in ["nope", [1, 2], 3, None]:
            self.assertEqual(self.plan_order({"v": 1, "checked": bad, "seen": bad}, cs), cs, repr(bad))
            store = MemStore({"v": 1, "checked": bad, "seen": bad})
            self.assertTrue(dc.record_checks([(cs[0], "completed")], store, now=self.NOW), repr(bad))

    def test_never_checked_sorts_ahead_of_a_stamp_of_zero(self):
        cs = clusters(2)
        record = {"v": 1, "checked": {dc.cluster_key(cs[0]): 0}}
        self.assertEqual(self.plan_order(record, cs), [cs[1], cs[0]])


class StoreFailureTest(unittest.TestCase):
    NOW = 10 * DAY

    def test_a_load_that_raises_does_not_save_over_the_record(self):
        cs = clusters(2)
        record = {"v": 1, "checked": {dc.cluster_key(cs[0]): 5.0}, "seen": {dc.cluster_key(cs[0]): 5.0}}
        store = RaisingLoadStore(dict(record))
        plan = dc.sweep_plan(cs, 1, 10, store, now=self.NOW)
        self.assertEqual(sorted(plan[0]), sorted(cs))
        self.assertEqual(store.saves, 0)
        self.assertEqual(store.state, record)
        store.fails = 1
        self.assertIs(dc.record_checks([(cs[1], "completed")], store, now=self.NOW), False)
        self.assertEqual(store.saves, 0)
        self.assertEqual(store.state, record)

    def test_a_newer_version_is_not_overwritten(self):
        cs = clusters(2)
        for v in [2, True, 1.0, "1"]:
            record = {"v": v, "checked": {"a/b/c": 1.0}, "cursor": 7}
            store = MemStore(dict(record))
            plan = dc.sweep_plan(cs, 1, 10, store, now=self.NOW)
            self.assertEqual(plan, [cs], repr(v))
            self.assertIs(dc.record_checks([(cs[0], "completed")], store, now=self.NOW), False, repr(v))
            self.assertEqual(store.saves, 0, repr(v))
            self.assertEqual(store.state, record, repr(v))

    def test_a_missing_or_malformed_v1_record_is_written(self):
        cs = clusters(1)
        for record in [None, {}, {"v": 1, "checked": "nope"}, {"checked": {"x": 1}}]:
            store = MemStore(record)
            dc.sweep_plan(cs, 1, 10, store, now=self.NOW)
            self.assertEqual(store.saves, 1, repr(record))
            self.assertIs(dc.record_checks([(cs[0], "completed")], store, now=self.NOW), True, repr(record))
            self.assertEqual(store.state["v"], 1)

    def test_a_save_that_raises_in_sweep_plan_still_returns_the_plan(self):
        cs = clusters(3)
        self.assertEqual(dc.sweep_plan(cs, 1, 10, RaisingSaveStore(), now=self.NOW), [cs])

    def test_record_checks_returns_false_for_any_save_exception(self):
        cs = clusters(1)
        for exc in [RuntimeError, ValueError, TypeError, OSError, KeyError]:
            self.assertIs(dc.record_checks([(cs[0], "completed")], RaisingSaveStore(exc=exc), now=1), False, exc)

    def test_record_checks_returns_a_bool(self):
        cs = clusters(1)
        for value, want in [(None, False), (0, False), ("", False), (1, True), ("ok", True)]:
            self.assertIs(dc.record_checks([(cs[0], "completed")], ReturnsStore(value), now=1), want, repr(value))


class PruneEdgeTest(unittest.TestCase):
    def test_a_cluster_unseen_for_exactly_the_limit_is_kept(self):
        cs = clusters(2)
        store = MemStore()
        dc.sweep_plan(cs, 1, 10, store, now=0)
        dc.sweep_plan(cs[:1], 1, 10, store, now=dc.PRUNE_AFTER_S)
        self.assertIn(dc.cluster_key(cs[1]), store.state["seen"])
        dc.sweep_plan(cs[:1], 1, 10, store, now=dc.PRUNE_AFTER_S + 1)
        self.assertNotIn(dc.cluster_key(cs[1]), store.state["seen"])

    def test_the_window_turns_round_up(self):
        # 20,001 in windows of 1,000 is 21 turns, not 20: kept 42 days.
        self.assertEqual(dc.prune_after_s(1000, 20001), 42 * DAY)
        self.assertEqual(dc.prune_after_s(1000, 20000), 40 * DAY)

    def test_record_checks_starts_the_prune_clock_of_an_unseen_cluster(self):
        cs = clusters(2)
        store = MemStore()
        dc.record_checks([(cs[1], "completed")], store, now=0)
        self.assertEqual(store.state["seen"][dc.cluster_key(cs[1])], 0)
        dc.sweep_plan(cs[:1], 1, 10, store, now=dc.PRUNE_AFTER_S + 1)
        self.assertNotIn(dc.cluster_key(cs[1]), store.state["checked"])

    def test_a_width_under_one_is_one(self):
        cs = clusters(3)
        self.assertEqual(dc.sweep_plan(cs, 2, 0, MemStore(), now=1), [[cs[0]], [cs[1]]])
        self.assertEqual(dc.sweep_plan(cs, 2, -5, MemStore(), now=1), [[cs[0]], [cs[1]]])


if __name__ == "__main__":
    unittest.main()

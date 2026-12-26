"""Each eval run's replay counts, written into its own results.json."""

import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import replay_records as R
from test_run_attribution import World, created, front, worker

POD = "inference-replay-shadow-abc12-xyz34"
NIGHT = "1790000000000000001"
COUNTS = ("replay_served_prompt_tokens", "replay_live_prompt_tokens", "replay_served_requests", "replay_requests")


class ReplayRecordsTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.world = World(root)
        self.keep = root
        self.copies = os.path.join(root, "copies")
        os.makedirs(self.copies)
        self.ts = 1_800_000_000.0

    def line(self, messages, fingerprint, mode="replay", served=False, prompt_tokens=100, tag=None):
        """One proxy request line, as the proxy logs it in `mode`."""
        entry = self.world.request(messages, fingerprint, tag=tag)
        self.ts += 1
        entry.update(mode=mode, ts=self.ts, roles=[m["role"] for m in messages], prompt_tokens=prompt_tokens)
        if mode == "replay":
            entry["served"] = served
            if served:
                entry["served_from"] = {"build": NIGHT}
        return entry

    def conversation(self, card, served, mode="replay", tokens=(100, 100)):
        """A worker's two requests: the opening, then the opening plus its answer and a tool result."""
        for messages, is_served, prompt in ((worker(card), served[0], tokens[0]),
                                            (worker(card, {"role": "assistant", "content": "ok"},
                                                    {"role": "user", "content": "result"}), served[1], tokens[1])):
            self.line(messages, f"fp-{card}-{len(messages)}", mode=mode, served=is_served, prompt_tokens=prompt)

    def run_with_record(self, case, rep, cards, record=None):
        self.world.run(case, rep, "pass", cards)
        path = self.results(case, rep)
        data = [dict(record or {}, trajectory=[{"name": "terminal", "task": c} for c in cards])]
        with open(path, "w") as handle:
            json.dump(data, handle)
        return path

    def results(self, case, rep):
        return os.path.join(self.world.root, "runs", f"{case}-{rep}", "results.json")

    def write_lines(self):
        logs = os.path.join(self.keep, "pods", POD, "logs")
        os.makedirs(logs, exist_ok=True)
        with open(os.path.join(logs, "seg.jsonl"), "w") as handle:
            handle.write("".join(json.dumps(e) + "\n" for e in self.world.lines))

    def annotate(self, **kwargs):
        self.write_lines()
        return R.annotate(self.keep, self.world.verdicts, [self.copies], **kwargs)

    def record(self, case, rep):
        with open(self.results(case, rep)) as handle:
            return json.load(handle)[0]

    def counts(self, case, rep):
        record = self.record(case, rep)
        return {k: record[k] for k in COUNTS + ("replay_counts_absent",) if k in record}

    def test_a_mixed_run_counts_served_and_live_prompt_tokens(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.conversation("t_00000001", (True, False), tokens=(100, 250))
        self.annotate()
        self.assertEqual(self.counts("case-a", 1), {
            "replay_served_prompt_tokens": 100, "replay_live_prompt_tokens": 250,
            "replay_served_requests": 1, "replay_requests": 2})

    def test_a_fully_served_run_records_zero_live_tokens(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.conversation("t_00000001", (True, True))
        self.annotate()
        record = self.record("case-a", 1)
        self.assertIn("replay_live_prompt_tokens", record, "zero live tokens is written, not left out")
        self.assertEqual(record["replay_live_prompt_tokens"], 0)
        self.assertEqual((record["replay_served_prompt_tokens"], record["replay_served_requests"],
                          record["replay_requests"]), (200, 2, 2))

    def test_a_run_in_shadow_mode_is_all_live(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.conversation("t_00000001", (False, False), mode="shadow", tokens=(100, 300))
        self.annotate()
        self.assertEqual(self.counts("case-a", 1), {
            "replay_served_prompt_tokens": 0, "replay_live_prompt_tokens": 400,
            "replay_served_requests": 0, "replay_requests": 2})

    def test_an_untagged_line_with_no_card_counts_toward_no_run(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.conversation("t_00000001", (True, False))
        self.line(front(), "fp-front", served=True, prompt_tokens=5000)
        self.annotate()
        self.assertEqual(self.counts("case-a", 1)["replay_requests"], 2)
        self.assertEqual(self.counts("case-a", 1)["replay_served_prompt_tokens"], 100)

    def test_a_line_with_no_card_counts_toward_the_run_its_tag_names_exactly(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.conversation("t_00000001", (False, False))
        self.line(front(), "fp-front-tagged", served=True, prompt_tokens=40, tag=World.tag("case-a", 1))
        self.line(front(), "fp-front-retried", served=True, prompt_tokens=7000,
                  tag=World.tag("case-a", 1, run_id="other-attempt"))
        self.annotate()
        self.assertEqual(self.counts("case-a", 1), {
            "replay_served_prompt_tokens": 40, "replay_live_prompt_tokens": 200,
            "replay_served_requests": 1, "replay_requests": 3})

    def test_a_tag_does_not_count_a_line_whose_cards_name_another_run(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.run_with_record("case-a", 2, ["t_00000002"])
        both = front(*created("t_00000001", "call_1"), *created("t_00000002", "call_2"))
        self.line(both, "fp-both", served=True, prompt_tokens=900, tag=World.tag("case-a", 1))
        self.annotate()
        for rep in (1, 2):
            self.assertEqual(self.counts("case-a", rep), {"replay_counts_absent": "no_line_matched_this_run"})

    def test_a_recording_nightlys_opening_with_no_card_counts_toward_its_conversations_run(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.line(front(), "fp-open", mode="record", prompt_tokens=30)
        self.line(front({"role": "assistant", "content": "A"}, *created("t_00000001")), "fp-cont",
                  mode="record", prompt_tokens=70)
        self.annotate()
        self.assertEqual(self.counts("case-a", 1), {
            "replay_served_prompt_tokens": 0, "replay_live_prompt_tokens": 100,
            "replay_served_requests": 0, "replay_requests": 2})

    def test_a_record_that_cannot_take_a_temp_file_does_not_stop_the_others(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.run_with_record("case-b", 1, ["t_00000002"])
        self.conversation("t_00000001", (True, False))
        self.conversation("t_00000002", (False, False))
        real = tempfile.mkstemp
        calls = []

        def first_fails(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("no space left on device")
            return real(*args, **kwargs)

        with mock.patch.object(R.tempfile, "mkstemp", side_effect=first_fails):
            self.annotate()
        written = [case for case in ("case-a", "case-b") if "replay_requests" in self.record(case, 1)]
        self.assertEqual(len(written), 1, "the write after the failed one still lands")

    def test_lines_kept_out_of_order_still_group_by_ts(self):
        # The continuation lands in the segment before its opening; sorted by ts,
        # the opening still joins its conversation and counts toward the run.
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.line(front(), "fp-open", mode="record", prompt_tokens=30)
        self.line(front({"role": "assistant", "content": "A"}, *created("t_00000001")), "fp-cont",
                  mode="record", prompt_tokens=70)
        self.world.lines.reverse()
        self.annotate()
        self.assertEqual(self.counts("case-a", 1)["replay_live_prompt_tokens"], 100)

    def test_a_line_without_a_numeric_ts_still_counts_by_its_own_card(self):
        for name, value in (("missing", None), ("text", "not-a-time"), ("boolean", True), ("nan", "nan"),
                            ("overflow", int("9" * 400))):
            with self.subTest(ts=name):
                self.setUp()
                self.run_with_record("case-a", 1, ["t_00000001"])
                self.conversation("t_00000001", (False, False), mode="record", tokens=(100, 250))
                if value is None:
                    del self.world.lines[-1]["ts"]
                else:
                    self.world.lines[-1]["ts"] = value
                stats = self.annotate()
                self.assertEqual(self.counts("case-a", 1)["replay_live_prompt_tokens"], 350)
                self.assertEqual(stats["undated_lines"], 1)

    def test_a_cardless_line_without_a_ts_joins_no_conversation_and_counts_toward_no_run(self):
        # The opening names no card and has no ts, so it cannot inherit the run
        # through its conversation; its continuation still counts.
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.line(front(), "fp-open", mode="record", prompt_tokens=30)
        del self.world.lines[-1]["ts"]
        self.line(front({"role": "assistant", "content": "A"}, *created("t_00000001")), "fp-cont",
                  mode="record", prompt_tokens=70)
        stats = self.annotate()
        self.assertEqual(self.counts("case-a", 1)["replay_live_prompt_tokens"], 70)
        self.assertEqual(stats["undated_lines"], 1)

    def test_an_undated_continuation_leaves_its_cardless_opening_without_a_run(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.line(front(), "fp-open", mode="record", prompt_tokens=30)
        self.line(front({"role": "assistant", "content": "A"}, *created("t_00000001")), "fp-cont",
                  mode="record", prompt_tokens=70)
        del self.world.lines[-1]["ts"]
        stats = self.annotate()
        self.assertEqual(self.counts("case-a", 1)["replay_live_prompt_tokens"], 70)
        self.assertEqual(stats["undated_lines"], 1)

    def test_only_lines_of_the_counted_modes_are_counted_as_undated(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.conversation("t_00000001", (False, False), mode="record")
        self.line(front(), "fp-shadow", mode="shadow", prompt_tokens=5)
        del self.world.lines[-1]["ts"]
        stats = self.annotate()
        self.assertEqual(stats["undated_lines"], 0, "a shadow line is not grouped, dated or not")

    def test_a_numeric_string_ts_is_dated_and_orders_with_the_rest(self):
        # Line.from_entry reads `ts` with float(), so "1800000001.0" sorts like 1800000001.0.
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.line(front(), "fp-open", mode="record", prompt_tokens=30)
        self.world.lines[-1]["ts"] = str(self.world.lines[-1]["ts"])
        self.line(front({"role": "assistant", "content": "A"}, *created("t_00000001")), "fp-cont",
                  mode="record", prompt_tokens=70)
        self.world.lines.reverse()
        stats = self.annotate()
        self.assertEqual(self.counts("case-a", 1)["replay_live_prompt_tokens"], 100)
        self.assertEqual(stats["undated_lines"], 0)

    def test_the_log_counts_counted_and_absent_runs_apart(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.run_with_record("case-a", 2, ["t_00000002"])
        self.run_with_record("case-a", 3, ["t_00000003"])
        self.conversation("t_00000001", (True, True))
        self.conversation("t_00000002", (False, True))
        stats = self.annotate()
        self.assertEqual((stats["runs"], stats["counted"], stats["absent"], stats["undated_lines"]), (3, 2, 1, 0))

    def test_a_run_no_line_matched_has_its_counts_absent_with_the_reason(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.run_with_record("case-a", 2, ["t_00000002"])
        self.conversation("t_00000001", (True, True))
        stats = self.annotate()
        self.assertEqual(self.counts("case-a", 2), {"replay_counts_absent": "no_line_matched_this_run"})
        self.assertEqual((stats["counted"], stats["absent"]), (1, 1))

    def test_with_no_proxy_lines_at_all_every_run_is_absent(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.annotate()
        self.assertEqual(self.counts("case-a", 1), {"replay_counts_absent": "no_proxy_lines"})

    def test_an_incomplete_collection_writes_every_run_absent(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.conversation("t_00000001", (True, True))
        self.annotate(absent_reason=R.ABSENT_COLLECTION_INCOMPLETE)
        self.assertEqual(self.counts("case-a", 1), {"replay_counts_absent": "collection_incomplete"})

    def test_annotating_twice_neither_doubles_the_counts_nor_rewrites_the_file(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.conversation("t_00000001", (True, False))
        self.assertEqual(self.annotate()["written"], 1)
        with open(self.results("case-a", 1)) as handle:
            first = handle.read()
        self.assertEqual(self.annotate()["written"], 0)
        with open(self.results("case-a", 1)) as handle:
            self.assertEqual(handle.read(), first)
        self.assertEqual(self.counts("case-a", 1)["replay_requests"], 2)

    def test_a_later_annotation_over_more_lines_replaces_the_counts_rather_than_adding_to_them(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.conversation("t_00000001", (True, False))
        self.annotate()
        self.line(front(), "fp-front-tagged", served=True, prompt_tokens=40, tag=World.tag("case-a", 1))
        self.annotate()
        self.assertEqual(self.counts("case-a", 1), {
            "replay_served_prompt_tokens": 140, "replay_live_prompt_tokens": 100,
            "replay_served_requests": 2, "replay_requests": 3})

    def test_a_later_annotation_replaces_an_earlier_one_whole(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.conversation("t_00000001", (True, False))
        self.annotate(absent_reason=R.ABSENT_COLLECTION_INCOMPLETE)
        self.annotate()
        self.assertNotIn("replay_counts_absent", self.record("case-a", 1))
        self.assertEqual(self.counts("case-a", 1)["replay_served_requests"], 1)
        self.annotate(absent_reason=R.ABSENT_COLLECTION_INCOMPLETE)
        self.assertEqual(self.counts("case-a", 1), {"replay_counts_absent": "collection_incomplete"})

    def test_every_other_field_of_the_record_is_kept(self):
        original = {"status": "completed", "tokens": {"input": 10, "output": 5, "total": 15},
                    "scores": {"VerificationCoverage": 1.0}, "output": "done"}
        self.run_with_record("case-a", 1, ["t_00000001"], record=original)
        self.conversation("t_00000001", (True, False))
        self.annotate()
        record = self.record("case-a", 1)
        for key, value in original.items():
            self.assertEqual(record[key], value, key)
        self.assertEqual(record["trajectory"], [{"name": "terminal", "task": "t_00000001"}])

    def test_a_record_written_as_an_object_is_annotated_in_place(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        path = self.results("case-a", 1)
        with open(path, "w") as handle:
            json.dump({"tokens": {"total": 3}, "trajectory": [{"name": "terminal", "task": "t_00000001"}]}, handle)
        self.conversation("t_00000001", (True, True))
        self.annotate()
        with open(path) as handle:
            data = json.load(handle)
        self.assertEqual((data["tokens"], data["replay_requests"]), ({"total": 3}, 2))

    def test_the_harness_copy_is_annotated_too(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        shutil.copyfile(self.results("case-a", 1), os.path.join(self.copies, "results_case-a_rep1.json"))
        self.conversation("t_00000001", (True, False))
        self.assertEqual(self.annotate()["written"], 2)
        with open(os.path.join(self.copies, "results_case-a_rep1.json")) as handle:
            self.assertEqual(json.load(handle)[0]["replay_served_requests"], 1)

    def test_lane_report_counts_with_the_same_join_without_the_tag(self):
        self.run_with_record("case-a", 1, ["t_00000001"])
        self.line(front(), "fp-front-tagged", served=True, tag=World.tag("case-a", 1))
        self.write_lines()
        import run_attribution as RA
        runs = RA.load_runs(self.world.verdicts)
        self.assertEqual(R.join(self.keep, runs).per_run, {})
        self.assertEqual(R.join(self.keep, runs, by_tag=True).per_run["case-a#1"]["requests"], 1)


if __name__ == "__main__":
    unittest.main()

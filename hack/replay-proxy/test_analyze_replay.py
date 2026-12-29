"""The replay-lane analysis over synthetic replay-mode lines."""

import contextlib
import io
import json
import shutil
import tempfile
import unittest

import analyze_replay
import replay_cache

TEMP_DIR = None


def setUpModule():
    global TEMP_DIR
    TEMP_DIR = tempfile.mkdtemp()


def tearDownModule():
    shutil.rmtree(TEMP_DIR, ignore_errors=True)


def line(request_id, ts, messages, served, tokens=100, build="b1", miss=None, served_from=None, mode="replay",
         eval_run=None):
    entry = {
        "event": "replay_shadow_request", "mode": mode, "request_id": request_id, "ts": ts,
        "job": {"kind": "nightly", "project": "p", "build": build},
        "fingerprint": "fp-" + request_id, "diag_settings_hash": "s", "diag_message_hashes": list(messages),
        "served": served, "prompt_tokens": tokens,
        # In these fixtures an assistant message's name starts with "a".
        "roles": ["assistant" if m.startswith("a") else "user" for m in messages],
    }
    if miss is not None:
        entry["miss"] = miss
    if served_from is not None:
        entry["served_from"] = {"build": served_from}
    if eval_run is not None:
        entry["eval_run"] = eval_run
    return entry


def write(entries):
    handle = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, dir=TEMP_DIR)
    with handle:
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")
    return handle.name


MISS_TOOL = {"role": "tool", "signature": "READY #/# -> READY #/#"}
MISS_USER = {"role": "user", "signature": "card ⟦TASK_#⟧ -> card t_#"}


def entries():
    return [
        # Conversation A: two served, then a tool-result miss, then live.
        line("a1", 1, ["s", "u"], True, served_from="rec-1"),
        line("a2", 2, ["s", "u", "a", "t"], True, served_from="rec-1"),
        line("a3", 3, ["s", "u", "a", "t", "a2", "t2"], False, miss=MISS_TOOL),
        line("a4", 4, ["s", "u", "a", "t", "a2", "t2", "a3", "t3"], False, miss=MISS_TOOL),
        # Conversation B: misses on its first request.
        line("b1", 1.5, ["s", "x"], False, tokens=500, miss=MISS_USER),
        # Conversation C: fully served.
        line("c1", 1.7, ["s", "y"], True, served_from="rec-2"),
        # A shadow line is not part of the lane.
        line("z1", 1.8, ["s", "u"], False, mode="shadow"),
    ]


class ConversationTest(unittest.TestCase):
    def test_a_request_extending_an_earlier_one_joins_its_conversation(self):
        convs = analyze_replay.conversations(analyze_replay.load([write(entries())]))
        self.assertEqual(sorted(len(c.lines) for c in convs), [1, 1, 4])

    def test_parallel_workers_with_the_same_opening_keep_their_own_conversations(self):
        convs = analyze_replay.conversations(analyze_replay.load([write([
            line("a1", 1, ["s", "u"], True), line("b1", 1.1, ["s", "u"], True),
            line("b2", 2, ["s", "u", "ab", "tb"], True), line("a2", 2.1, ["s", "u", "aa", "ta"], True),
            line("b3", 3, ["s", "u", "ab", "tb", "ab2", "tb2"], True),
        ])]))
        # The two openings are indistinguishable, so which worker is which is arbitrary;
        # the two continuations must still land in different conversations.
        self.assertEqual(sorted(len(c.lines) for c in convs), [2, 3])
        self.assertFalse(any({"a2", "b2"} <= {l.request_id for l in c.lines} for c in convs))

    def test_a_retry_stays_in_its_own_conversation(self):
        convs = analyze_replay.conversations(analyze_replay.load([write([
            line("a1", 1, ["s", "u"], True), line("b1", 1.1, ["s", "u"], True),
            line("a2", 2, ["s", "u", "aa", "ta"], True), line("a2r", 2.1, ["s", "u", "aa", "ta"], True),
            line("b2", 3, ["s", "u", "ab", "tb"], True),
        ])]))
        self.assertEqual(sorted(sorted(l.request_id for l in c.lines) for c in convs), [["a1", "a2", "a2r"], ["b1", "b2"]])

    def test_a_branch_from_an_earlier_request_rejoins_its_conversation(self):
        convs = analyze_replay.conversations(analyze_replay.load([write([
            line("a1", 1, ["s", "u"], True), line("a2", 2, ["s", "u", "a", "t"], True),
            line("a3", 3, ["s", "u", "a", "t", "a2", "t2"], True),
            line("a4", 4, ["s", "u", "a", "t", "a2x", "t2x"], True),
        ])]))
        self.assertEqual(len(convs), 1)

    def test_a_conversation_chain_is_the_miss_index_prefix_chain(self):
        (parsed,) = analyze_replay.load([write([line("a1", 1, ["s", "u"], True)])])
        self.assertEqual(parsed.chain, list(replay_cache.prefix_keys("s", ["s", "u"]))[1:])

    def test_the_same_messages_in_another_build_are_another_conversation(self):
        convs = analyze_replay.conversations(analyze_replay.load([write([
            line("a1", 1, ["s", "u"], True), line("a2", 2, ["s", "u", "a"], True, build="b2"),
        ])]))
        self.assertEqual(len(convs), 2)


class SummaryTest(unittest.TestCase):
    def test_served_rates_and_first_misses(self):
        report = analyze_replay.summarize(analyze_replay.load([write(entries())]))
        self.assertEqual(report["conversations"], 3)
        self.assertEqual(report["prompt_tokens"], 1000)
        self.assertEqual(report["served_token_percent"], 30.0)
        self.assertEqual(report["served_before_first_miss_token_percent"], 30.0)
        self.assertEqual(report["first_miss_tokens_lost_by_role"], {"user": 500, "tool": 200})
        top = report["first_miss_tokens_lost_by_signature"][0]
        self.assertEqual((top["role"], top["tokens_lost"]), ("user", 500))
        a = next(c for c in report["per_conversation"] if c["first_request_id"] == "a1")
        self.assertEqual((a["served_requests_before_first_miss"], a["served_tokens_before_first_miss"]), (2, 200))
        self.assertEqual((a["first_miss_index"], a["first_miss_role"], a["tokens_lost"]), (2, "tool", 200))
        c = next(c for c in report["per_conversation"] if c["first_request_id"] == "c1")
        self.assertNotIn("first_miss_index", c)

    def test_lines_left_out_by_serve_cases_are_counted_apart_from_the_rates(self):
        not_served = {"role": "case_not_served"}
        unlisted = [
            line("x1", 10, ["sx", "ux"], False, tokens=400, miss=not_served),
            line("x2", 11, ["sx", "ux", "ax", "tx"], False, tokens=600, miss=not_served),
        ]
        report = analyze_replay.summarize(analyze_replay.load([write(entries() + unlisted)]))
        self.assertEqual((report["case_not_served_requests"], report["case_not_served_prompt_tokens"]), (2, 1000))
        self.assertEqual(report["conversations"], 3)
        self.assertEqual(report["prompt_tokens"], 1000)
        self.assertEqual(report["served_token_percent"], 30.0)
        self.assertNotIn("case_not_served", report["first_miss_tokens_lost_by_role"])

    def test_an_untagged_line_inside_a_listed_conversation_is_its_first_miss(self):
        not_served = {"role": "case_not_served"}
        for tag in (None, "not-a-tag"):
            with self.subTest(tag=tag):
                mixed = [
                    line("m1", 20, ["sm", "um"], True, served_from="rec-1"),
                    line("m2", 21, ["sm", "um", "am", "tm"], False, miss=not_served, eval_run=tag),
                    line("m3", 22, ["sm", "um", "am", "tm", "am2", "tm2"], False, miss=MISS_TOOL),
                ]
                report = analyze_replay.summarize(analyze_replay.load([write(entries() + mixed)]))
                self.assertEqual((report["case_not_served_requests"], report["conversations"]), (0, 4))
                m = next(c for c in report["per_conversation"] if c["first_request_id"] == "m1")
                self.assertEqual((m["first_miss_index"], m["first_miss_role"], m["tokens_lost"]),
                                 (1, "case_not_served", 200))

    def test_a_tagged_unlisted_worker_never_takes_a_listed_workers_continuation(self):
        # Same build, identical openings: grouped together, B2 would take A1's
        # conversation and A2 B1's, leaving both mixed and in the rates.
        not_served = {"role": "case_not_served"}
        report = analyze_replay.summarize(analyze_replay.load([write([
            line("a1", 1, ["s", "u"], True, eval_run="r1/listed/1"),
            line("b1", 1.1, ["s", "u"], False, miss=not_served, eval_run="r1/unlisted/1"),
            line("b2", 2, ["s", "u", "ab", "tb"], False, miss=not_served, eval_run="r1/unlisted/1"),
            line("a2", 2.1, ["s", "u", "aa", "ta"], True, eval_run="r1/listed/1"),
        ])]))
        self.assertEqual((report["requests"], report["conversations"]), (2, 1))
        self.assertEqual(report["served_token_percent"], 100.0)
        self.assertEqual(report["case_not_served_requests"], 2)
        self.assertNotIn("case_not_served", report["first_miss_tokens_lost_by_role"])

    def test_the_text_report_names_what_serve_cases_left_out(self):
        unlisted = [line("x1", 10, ["sx", "ux"], False, tokens=400, miss={"role": "case_not_served"})]
        text = analyze_replay.render(analyze_replay.summarize(analyze_replay.load([write(entries() + unlisted)])))
        self.assertIn("left out by REPLAY_SERVE_CASES", text)
        self.assertIn("1 requests, 400 prompt tokens", text)

    def test_an_undated_line_is_counted_apart_and_never_crashes_the_report(self):
        for name, value in (("missing", None), ("text", "not-a-time"), ("boolean", True), ("nan", "nan"),
                            ("infinite", float("inf")), ("overflow", int("9" * 400))):
            with self.subTest(ts=name):
                undated = line("u1", 0, ["s", "u"], True, tokens=900)
                if value is None:
                    del undated["ts"]
                else:
                    undated["ts"] = value
                # json.dumps writes inf as Infinity and a huge int whole; both read back as written.
                handle = write(entries() + [undated])
                lines, count = analyze_replay.load_counted([handle])
                self.assertEqual(count, 1)
                self.assertNotIn("u1", [l.request_id for l in lines])
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(analyze_replay.main([handle, "--json"]), 0)
                report = json.loads(out.getvalue())
                self.assertEqual((report["undated_requests"], report["prompt_tokens"]), (1, 1000))

    def test_a_hit_after_the_first_miss_counts_as_served_but_not_before_it(self):
        report = analyze_replay.summarize(analyze_replay.load([write([
            line("a1", 1, ["s", "u"], False, miss=MISS_USER),
            line("a2", 2, ["s", "u", "a", "t"], True),
        ])]))
        self.assertEqual(report["served_token_percent"], 50.0)
        self.assertEqual(report["served_before_first_miss_token_percent"], 0.0)

    def test_lost_lines_are_counted(self):
        lost = [
            {"event": "replay_shadow_request", "mode": "replay", "ts": 1.5, "job": {"build": "b1"}, "status": 200,
             "error": "analysis_dropped", "served": False},
            {"event": "replay_shadow_request", "mode": "replay", "ts": 1.6, "job": {"build": "b1"}, "status": 200,
             "error": "RuntimeError", "served": True, "served_from": {"build": "rec-1"}},
            {"event": "replay_shadow_request", "mode": "shadow", "ts": 1.7, "error": "RuntimeError", "served": False},
        ]
        report = analyze_replay.summarize(analyze_replay.load([write(entries() + lost)]))
        self.assertEqual((report["lost_requests"], report["lost_requests_served"], report["lost_requests_not_served"]),
                         (2, 1, 1))
        self.assertEqual((report["requests"], report["conversations"], report["prompt_tokens"]), (6, 3, 1000))

    def test_served_through_answer_slots_is_reported_apart(self):
        lines = [line("x1", 1, ["m1"], True, tokens=300), line("x2", 2, ["m1", "m2"], True, tokens=100)]
        lines[0]["served_via"], lines[1]["served_via"] = "exact", "answer_slots"
        report = analyze_replay.summarize(analyze_replay.load([write(lines)]))
        self.assertEqual(report["served_token_percent"], 100.0)
        self.assertEqual(report["served_via_answer_slots_token_percent"], 25.0)

    def test_verdict_join(self):
        verdicts = {"b1": "pass", "rec-1": "pass", "rec-2": "fail"}
        report = analyze_replay.summarize(analyze_replay.load([write(entries())]), verdicts)
        # A: b1 pass vs rec-1 pass; C: b1 pass vs rec-2 fail; B: nothing served, unknown.
        self.assertEqual(report["verdicts"], {"match": 1, "mismatch": 1, "unknown": 1})

    def test_main_prints_text_and_json(self):
        path = write(entries())
        verdicts = write([])
        with open(verdicts, "w") as handle:
            json.dump({"b1": "pass", "rec-1": "pass"}, handle)
        for args in ([path, "--verdicts", verdicts], [path, "--json"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(analyze_replay.main(args), 0)
            self.assertIn("30.0", out.getvalue())


class SeveralAnswersTest(unittest.TestCase):
    """How many served requests came from keys with several answers, and whether more than one was served."""

    def test_counts_keys_with_several_answers_and_which_were_served(self):
        served = []
        for n, (key, alternates, alternate) in enumerate((("k1", 2, "x"), ("k1", 2, "y"), ("k2", 3, "x"),
                                                          ("k2", 3, "x"), ("k3", 1, "x"))):
            entry = line(f"r{n}", n, ["s", f"u{n}"], True)
            entry.update(fingerprint=key, alternates=alternates, served_alternate=alternate)
            served.append(entry)
        old = line("old", 9, ["s", "u9"], True)  # written before the proxy logged answers per key
        report = analyze_replay.summarize(analyze_replay.load([write(served + [old])]))
        self.assertEqual(report["served_requests_from_keys_with_several_answers"], 4)
        self.assertEqual(report["keys_with_several_answers_served"], 2)
        self.assertEqual(report["keys_with_more_than_one_answer_served"], 1)
        self.assertIn("1 of 2 such keys", analyze_replay.render(report))

    def test_slot_hits_count_under_the_key_they_were_served_from(self):
        # Two requests with keys of their own, both served through answer
        # slots from key k1's two answers: one key, both answers served.
        served = []
        for n, alternate in enumerate(("x", "y")):
            entry = line(f"r{n}", n, ["s", f"u{n}"], True)
            entry.update(fingerprint=f"own-{n}", served_key="k1", served_via="answer_slots", alternates=2,
                         served_alternate=alternate)
            served.append(entry)
        report = analyze_replay.summarize(analyze_replay.load([write(served)]))
        self.assertEqual(report["keys_with_several_answers_served"], 1)
        self.assertEqual(report["keys_with_more_than_one_answer_served"], 1)


if __name__ == "__main__":
    unittest.main()

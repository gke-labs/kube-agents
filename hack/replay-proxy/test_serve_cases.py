"""REPLAY_SERVE_CASES: replay serves only the listed cases' requests; everything else goes live."""

import dataclasses
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

import replay_cache
import replay_proxy
from test_replay_mode import SlotCacheCase, show, shown
from test_replay_proxy import FakeLiteLLM, ProxyTestCase, chat

HERE = Path(__file__).resolve().parent
COMPLETIONS = "/v1/chat/completions"
EVAL_RUN = "X-Kube-Agents-Eval-Run"
SUBPROCESS_TIMEOUT_SECONDS = 30
CHART_SCHEMA = "charts/kube-agents/values.schema.json"


class ConfigTest(unittest.TestCase):
    def test_the_list_is_read_comma_separated_and_blank_is_empty(self):
        for value, cases in (("a,b", ("a", "b")), (" a , b ,", ("a", "b")), ("", ()), (" , ", ())):
            with self.subTest(value=value):
                self.assertEqual(replay_proxy.Config.from_env({"REPLAY_SERVE_CASES": value}).serve_cases, cases)
        self.assertEqual(replay_proxy.Config.from_env({}).serve_cases, ())

    def test_an_id_that_is_not_a_case_id_refuses_to_start_in_every_mode(self):
        for mode in ("replay", "record", "shadow"):
            for bad in ("has space", "-leading-dash", "a/b", "x" * 81, "ünï"):
                with self.subTest(mode=mode, bad=bad), self.assertRaises(ValueError) as caught:
                    replay_proxy.ShadowProxy(replay_proxy.Config(
                        mode=mode, allow_serve=mode == "replay", serve_cases=("good-case", bad)))
                self.assertIn("REPLAY_SERVE_CASES", str(caught.exception))

    def test_the_chart_schema_takes_exactly_the_ids_the_proxy_takes(self):
        schema = json.loads((HERE.parent.parent / CHART_SCHEMA).read_text())
        pattern = schema["properties"]["litellm"]["properties"]["replayShadow"]["properties"]["serveCases"]["items"]["pattern"]
        self.assertEqual(pattern, "^" + replay_proxy.CASE_ID_RE.pattern + "$")

    def test_main_exits_non_zero_on_a_bad_id(self):
        env = dict(os.environ, REPLAY_MODE="replay", REPLAY_ALLOW_SERVE="yes", REPLAY_LISTEN_PORT="0",
                   REPLAY_SERVE_CASES="good-case,not a case")
        done = subprocess.run([sys.executable, str(HERE / "replay_proxy.py")], env=env, capture_output=True,
                              text=True, timeout=SUBPROCESS_TIMEOUT_SECONDS)
        self.assertEqual(done.returncode, replay_proxy.EXIT_BAD_CONFIG)
        self.assertIn("REPLAY_SERVE_CASES", done.stderr)


class ServeCasesTest(ProxyTestCase):
    """End to end: a recorded request replayed under a list."""

    def setUp(self):
        super().setUp()
        _, record_port, record_out = self.start_proxy(mode="record", job_kind="nightly", job_build="7")
        self.request("POST", COMPLETIONS, chat("t_11111111", stream=False), port=record_port)
        self.lines(1, record_out)

    def replay(self, serve_cases):
        _, port, out = self.start_proxy(mode="replay", allow_serve=True, job_build="99", serve_cases=serve_cases)
        return port, out

    def send(self, port, out, tag=None):
        """One replayed request; (served, its line, model calls it made)."""
        calls = len(FakeLiteLLM.calls)
        done = len(out.getvalue().splitlines())
        status, headers, _ = self.request("POST", COMPLETIONS, chat("t_22222222", stream=False), port=port,
                                          headers={EVAL_RUN: tag} if tag is not None else None)
        self.assertEqual(status, 200)
        line = self.lines(done + 1, out)[done]
        return headers.get("x-replay-served") == "true", line, len(FakeLiteLLM.calls) - calls

    def test_a_listed_case_is_served(self):
        port, out = self.replay(("case-a", "case-b"))
        served, line, calls = self.send(port, out, "night-1/case-a/1")
        self.assertEqual((served, line["served"], calls), (True, True, 0))
        self.assertNotIn("miss", line)

    def test_an_unlisted_untagged_or_malformed_request_goes_live_and_says_why(self):
        port, out = self.replay(("case-a",))
        for tag in ("night-1/case-c/1", None, "", "case-a", "night-1/case-a", "night-1/case-a/x", "/case-a/1"):
            with self.subTest(tag=tag):
                served, line, calls = self.send(port, out, tag)
                self.assertEqual((served, line["served"], calls), (False, False, 1))
                self.assertEqual(line["miss"], {"role": "case_not_served"})

    def test_an_empty_list_serves_every_request_as_before(self):
        port, out = self.replay(())
        for tag in ("night-1/case-c/1", None, "malformed"):
            with self.subTest(tag=tag):
                served, line, calls = self.send(port, out, tag)
                self.assertEqual((served, calls), (True, 0))

    def test_the_start_line_names_the_list(self):
        proxy, _, _ = self.start_proxy(mode="replay", allow_serve=True, serve_cases=("case-b", "case-a"))
        self.assertEqual(proxy.startup_line()["serve_cases"], ["case-a", "case-b"])
        self.assertEqual(self.proxy.startup_line()["serve_cases"], [])

    def test_record_and_shadow_ignore_the_list(self):
        for mode in ("record", "shadow"):
            with self.subTest(mode=mode):
                proxy, port, out = self.start_proxy(mode=mode, serve_cases=("case-a",))
                status, _, _ = self.request("POST", COMPLETIONS, chat("t_33333333", stream=False), port=port)
                self.assertEqual(status, 200)
                line = self.lines(1, out)[0]
                self.assertNotIn("miss", line)
                if mode == "record":
                    self.assertIn("recorded", line, "an untagged request is still recorded")


class ServeCasesLookupTest(SlotCacheCase):
    """Every serving path in lookup respects the list: alternates and answer slots too."""

    def listing(self, cases):
        proxy = replay_proxy.ShadowProxy(dataclasses.replace(self.proxy().config, serve_cases=cases))
        self.addCleanup(proxy.close)
        return proxy

    def test_a_key_with_several_answers_serves_only_a_listed_case(self):
        body = {"model": "m", "messages": [{"role": "user", "content": "work kanban task t_bbbbbbbb"}]}
        first = self.recorded(body, {"role": "assistant", "content": "Looking at the card."})
        self.recorded(body, {"role": "assistant", "content": "On it, reading the board."})
        self.assertEqual(len(replay_cache.AnswerCache(self.cache_dir).answers(first["fingerprint"])), 2)
        proxy = self.listing(("case-a",))
        hit, _ = proxy.lookup(body, time.time(), eval_run="night-1/case-a/1")
        self.assertIsNotNone(hit)
        self.assertEqual(hit[5], 2, "drawn from the key's two answers")
        for tag in ("night-1/case-b/1", None):
            with self.subTest(tag=tag):
                self.assertEqual(proxy.lookup(body, time.time(), eval_run=tag), (None, None))

    def test_an_answer_slot_serves_only_a_listed_case(self):
        def body(arguments, ticket):
            return {"model": "m", "messages": [
                {"role": "user", "content": "work kanban task t_bbbbbbbb"}, show(arguments), shown(ticket)]}

        bob = body({"task_id": "t_bbbbbbbb"}, "ticket Latte for web-7d4b9c8f6d-x2k9p")
        alice = body({}, "ticket Latte for web-5f6c7d8b9c-m8n7q")
        self.record(bob, {"role": "assistant", "content": "restart web-7d4b9c8f6d-x2k9p"}, others=[alice])
        proxy = self.listing(("case-a",))
        hit, _ = proxy.lookup(alice, time.time(), eval_run="night-1/case-a/1")
        self.assertIsNotNone(hit)
        self.assertEqual(hit[3], "answer_slots")
        self.assertEqual(proxy.lookup(alice, time.time(), eval_run="night-1/case-b/1"), (None, None))
        self.assertEqual(proxy.lookup(alice, time.time()), (None, None), "untagged")


if __name__ == "__main__":
    unittest.main()

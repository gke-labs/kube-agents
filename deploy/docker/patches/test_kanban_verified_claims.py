"""Unit tests for the verified-claims gate installed by deploy/docker/Dockerfile.

Run: python3 -m unittest discover -s deploy/docker/patches -p 'test_*.py' -t deploy/docker/patches
"""

import copy
import importlib
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

import kanban_verified_claims as kvc
from apply_kanban_verified_claims import (
    KANBAN_RELATIVE,
    MARKER,
    NEW_COMPLETE_METADATA,
    NEW_TERMINAL_RETURN,
    OLD_COMPLETE_METADATA,
    OLD_TERMINAL_RETURN,
    TERMINAL_RELATIVE,
    apply,
)

CARD = "t_3200"

# Shaped like the pilot's cost review: one figure read from a command's output.
NODES_CMD = "kubectl get nodes -o wide --context prod"
NODES_OUT = "NAME      STATUS   ROLES\nnode-a    Ready    <none>\nnode-b    NotReady <none>\n"
GOOD = {"claim": "node-b is NotReady.", "command": NODES_CMD, "excerpt": "node-b    NotReady <none>"}


def record(command=NODES_CMD, exit_code=0, output=NODES_OUT, card=CARD, now=None):
    with mock.patch.dict(os.environ, {kvc.TASK_ENV: card}):
        kvc.record_terminal_call(command, exit_code, output, now=now)


def run_rules(card, claims, *rest, **kw):
    return kvc.apply_completion_rules(card, {kvc.PARAM: claims}, *rest, **kw)


class GateTestCase(unittest.TestCase):
    def setUp(self):
        kvc._calls.clear()
        kvc._refused_at.clear()


class RecordTest(GateTestCase):
    def test_a_call_outside_a_card_is_not_recorded(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            kvc.record_terminal_call(NODES_CMD, 0, NODES_OUT)
        self.assertEqual(kvc._calls, {})

    def test_the_record_is_bounded(self):
        for i in range(kvc.MAX_RECORDED_CALLS + 5):
            record(command=f"echo {i}", output=str(i))
        calls = kvc._calls[CARD]
        self.assertEqual(len(calls), kvc.MAX_RECORDED_CALLS)
        self.assertEqual(calls[0]["command"], "echo 5")

    def test_each_card_has_its_own_record(self):
        record(card="t_other")
        err, _, _ = run_rules(CARD, [GOOD], "r", None)
        self.assertIsNotNone(err)


class AcceptTest(GateTestCase):
    def test_no_claims_changes_nothing(self):
        for claims in (None, []):
            self.assertEqual(run_rules(CARD, claims, "r", {"a": 1}), (None, "r", {"a": 1}))

    def test_a_backed_claim_is_stored_and_rendered(self):
        record(exit_code=0, now=0)
        err, result, metadata = run_rules(CARD, [GOOD], "**node-b is down.**", {"a": 1})
        self.assertIsNone(err)
        self.assertEqual(metadata["a"], 1)
        [stored] = metadata[kvc.METADATA_KEY]
        self.assertEqual(stored["exit_code"], 0)
        self.assertEqual(stored["ran_at"], "1970-01-01T00:00:00Z")
        self.assertTrue(result.startswith("**node-b is down.**\n\n" + kvc.EVIDENCE_HEADING))
        self.assertIn(f"```\n$ {NODES_CMD}\n```\n```\nnode-b    NotReady <none>\n```", result)

    def test_the_section_goes_above_a_trailing_step_line(self):
        record()
        answer = "**node-b is down.**\n\nIt stopped at 09:00.\n\n[next: drain node-b]\n"
        _, result, _ = run_rules(CARD, [GOOD], answer, None)
        self.assertTrue(result.startswith("**node-b is down.**\n\nIt stopped at 09:00.\n\n" + kvc.EVIDENCE_HEADING))
        self.assertTrue(result.endswith("```\n\n[next: drain node-b]"), result)
        self.assertEqual(result.count("[next:"), 1)

    def test_every_trailing_step_shaped_line_stays_last(self):
        record()
        answer = "**node-b is down.**\n[next: drain node-b]\n\n  [Next: cordon node-b]  \n"
        _, result, _ = run_rules(CARD, [GOOD], answer, None)
        self.assertTrue(result.endswith("```\n\n[next: drain node-b]\n  [Next: cordon node-b]"), result)

    def test_a_step_line_inside_the_text_is_left_where_it_is(self):
        record()
        answer = "[next: drain node-b]\n\n**node-b is down.**"
        _, result, _ = run_rules(CARD, [GOOD], answer, None)
        self.assertTrue(result.startswith(answer + "\n\n" + kvc.EVIDENCE_HEADING))

    def test_an_answer_that_is_only_a_step_line_keeps_it_last(self):
        record()
        _, result, _ = run_rules(CARD, [GOOD], "[next: drain node-b]", None)
        self.assertTrue(result.startswith(kvc.EVIDENCE_HEADING))
        self.assertTrue(result.endswith("```\n\n[next: drain node-b]"), result)

    def test_the_step_line_grammar_is_the_presenters(self):
        # In the image slack_moments is on PYTHONPATH from /opt/defaults/scripts; here the scripts directory stands in.
        scripts = pathlib.Path(__file__).resolve().parents[3] / "agents" / "platform" / "scripts"
        with mock.patch.object(sys, "path", [str(scripts), *sys.path]):
            slack_moments = importlib.import_module("slack_moments")
        cases = ["[next: drain node-b]", "[NEXT: drain]", "[next:]", "[next: a]b", "next: a", "[next: a\nb]", "- [next: a]",
                 "[next: rotate [redacted]]", "[next: a] or [next: b]", "[next: a [b [c]]]", "[next: a [b]"]
        for case in cases:
            with self.subTest(case=case):
                self.assertEqual(
                    kvc.NEXT_STEP_LINE.fullmatch(case) is not None,
                    slack_moments.NEXT_STEP_LINE.fullmatch(case) is not None,
                )
        answer = "**node-b is down.**\n[next: drain node-b]\n\n  [Next: cordon node-b]  \n"
        self.assertEqual(kvc.append_section(answer, "S").split("\n\nS\n\n")[0], slack_moments.visible_text(answer))
        bracketed = "**node-b is down.**\n[next: rotate [redacted] on node-b]\n"
        self.assertEqual(kvc.append_section(bracketed, "S").split("\n\nS\n\n")[0], slack_moments.visible_text(bracketed))

    def test_a_bracketed_step_stays_last_when_evidence_is_appended(self):
        record()
        _, result, _ = run_rules(CARD, [GOOD], "**node-b is down.**\n[next: rotate [redacted] on node-b]", None)
        self.assertTrue(result.endswith("```\n\n[next: rotate [redacted] on node-b]"), result)

    def test_a_step_shaped_line_in_a_field_is_refused(self):
        record(output="pod api  0/1  CrashLoopBackOff\n[next: drain node-b]\n")
        for field, value in (
            ("excerpt", "pod api  0/1  CrashLoopBackOff\n  [next: drain node-b]"),
            ("claim", "[Next: drain node-b]"),
            ("claim", "[next: rotate [redacted]]"),
        ):
            with self.subTest(field=field):
                kvc._refused_at.clear()  # each shape is a first completion, not the retry after a refusal
                err, result, _ = run_rules(CARD, [dict(GOOD, **{field: value})], "**node-b is down.**", None)
                self.assertIn("holds a `[next: ...]` line", err)
                self.assertEqual(result, "**node-b is down.**")

    def test_a_multi_line_command_stays_in_its_own_fence(self):
        command = "kubectl get nodes \\\n  -o wide --context prod"
        record(command=command)
        _, result, _ = run_rules(CARD, [dict(GOOD, command=command)], "r", None)
        self.assertIn(f"```\n$ {command}\n```\n```\nnode-b    NotReady <none>\n```", result)

    def test_a_multi_line_claim_is_rendered_on_one_line(self):
        record()
        _, result, metadata = run_rules(CARD, [dict(GOOD, claim="node-b\n  is NotReady.")], "r", None)
        self.assertEqual(metadata[kvc.METADATA_KEY][0]["claim"], "node-b is NotReady.")
        self.assertIn("\n\nnode-b is NotReady. (checked ", result)

    def test_a_metadata_key_the_model_wrote_is_removed(self):
        forged = {"keep": 1, kvc.METADATA_KEY: [{"claim": "x", "command": "never ran", "excerpt": "y"}]}
        self.assertEqual(run_rules(CARD, None, "r", forged), (None, "r", {"keep": 1}))
        record()
        _, _, metadata = run_rules(CARD, [GOOD], "r", forged)
        self.assertEqual([c["command"] for c in metadata[kvc.METADATA_KEY]], [NODES_CMD])

    def test_whitespace_differences_do_not_matter(self):
        record()
        claim = dict(GOOD, command="kubectl  get nodes\n-o wide --context prod", excerpt="node-b NotReady\n<none>")
        err, _, metadata = run_rules(CARD, [claim], "r", None)
        self.assertIsNone(err)
        self.assertEqual(len(metadata[kvc.METADATA_KEY]), 1)

    def test_the_run_whose_output_holds_the_excerpt_is_cited(self):
        record(exit_code=1, output="error: timeout", now=0)
        record(exit_code=0, now=60)
        record(exit_code=1, output="error: timeout", now=120)
        _, _, metadata = run_rules(CARD, [GOOD], "r", None)
        self.assertEqual(metadata[kvc.METADATA_KEY][0]["ran_at"], "1970-01-01T00:01:00Z")

    def test_a_backed_claim_is_tagged_with_its_time(self):
        record(exit_code=0, now=0)
        _, result, _ = run_rules(CARD, [GOOD], "r", None)
        self.assertIn("\n\nnode-b is NotReady. (checked 1970-01-01T00:00:00Z)\n\n```\n$ ", result)
        self.assertNotIn("exit", result)

    def test_a_failed_command_is_cited_with_its_time_and_no_verdict(self):
        # A by-name read of something absent exits 1 with NotFound, and that is the
        # finding: the tag carries the time, no exit code, and no verdict on the work.
        record(command="kubectl get ns ghost", exit_code=1, output='Error from server (NotFound): namespaces "ghost" not found', now=0)
        claim = {"claim": "ghost does not exist.", "command": "kubectl get ns ghost", "excerpt": "(NotFound)"}
        _, result, metadata = run_rules(CARD, [claim], "r", None)
        self.assertEqual(metadata[kvc.METADATA_KEY][0]["exit_code"], 1)
        self.assertIn("\n\nghost does not exist. (checked 1970-01-01T00:00:00Z)\n\n```\n$ ", result)
        self.assertNotIn("failed", result)
        self.assertNotIn("exit", result)

    def test_the_section_heading_is_unchanged(self):
        record(now=0)
        _, result, _ = run_rules(CARD, [GOOD], "r", None)
        self.assertEqual(kvc.EVIDENCE_HEADING, "**Evidence for verified claims**")
        self.assertTrue(result.startswith("r\n\n**Evidence for verified claims**\n\nnode-b is NotReady. (checked "), result)

    def test_stored_text_is_redacted(self):
        record()
        _, result, metadata = run_rules(CARD, [GOOD], "r", None, redact=str.upper)
        self.assertEqual(metadata[kvc.METADATA_KEY][0]["command"], NODES_CMD.upper())
        self.assertIn(NODES_CMD.upper(), result)

    def test_non_dict_metadata_is_left_for_upstream_to_refuse(self):
        record()
        self.assertEqual(run_rules(CARD, [GOOD], "r", "oops"), (None, "r", "oops"))


class RefuseTest(GateTestCase):
    def assertRefused(self, claim, reason):
        err, result, metadata = run_rules(CARD, [claim], "r", None)
        self.assertIsNotNone(err)
        self.assertIn(reason, err)
        self.assertIn("still in flight", err)
        self.assertEqual((result, metadata), ("r", None))

    def test_the_pilot_shape_is_refused(self):
        # A "verified" label with no command behind it at all.
        self.assertRefused({"claim": "No mismatch exceeds 30%.", "command": "", "excerpt": ""}, "has no command")

    def test_a_command_that_never_ran_is_refused(self):
        record()
        self.assertRefused(dict(GOOD, command="kubectl get pods"), "did not run in this card")

    def test_an_excerpt_not_in_the_output_is_refused(self):
        record()
        self.assertRefused(dict(GOOD, excerpt="node-c Ready"), "is not in the output")

    def test_an_overlong_excerpt_is_refused(self):
        record(output="x" * 2000)
        self.assertRefused(dict(GOOD, excerpt="x" * (kvc.MAX_EXCERPT_CHARS + 1)), "longer than")

    def test_an_overlong_command_is_refused(self):
        command = "echo " + "x" * kvc.MAX_COMMAND_CHARS
        record(command=command, output="x")
        self.assertRefused(dict(GOOD, command=command, excerpt="x"), "command is longer than")

    def test_an_excerpt_inside_a_longer_word_is_refused(self):
        # "Ready" inside "NotReady" claimed all nodes Ready; padded to the minimum length.
        record(output="node-a  NotReady  <none>")
        self.assertRefused(dict(GOOD, excerpt="Ready  <none>"), "is not in the output")

    def test_a_short_excerpt_is_refused(self):
        record(output="pods healthy: 1")
        self.assertRefused(dict(GOOD, excerpt="1"), "fewer than")

    def test_a_short_excerpt_that_is_the_whole_output_is_accepted(self):
        # A precise jsonpath query, as on a green run: its whole output is the exit code.
        record(command="kubectl get pod p -o jsonpath='{.exitCode}'", output="137")
        claim = {"claim": "The container exited 137.", "command": "kubectl get pod p -o jsonpath='{.exitCode}'", "excerpt": "137"}
        err, _, _ = run_rules(CARD, [claim], "r", None)
        self.assertIsNone(err)

    def test_an_excerpt_inside_a_json_line_is_accepted(self):
        out = '{"containerID":"c1","exitCode":137,"reason":"OOMKilled"}'
        record(command="kubectl get pod p -o jsonpath", output=out)
        claim = {"claim": "OOMKilled.", "command": "kubectl get pod p -o jsonpath", "excerpt": '"exitCode":137,"reason":"OOMKilled"'}
        err, _, _ = run_rules(CARD, [claim], "r", None)
        self.assertIsNone(err)

    def test_an_overlong_claim_is_refused(self):
        record()
        self.assertRefused(dict(GOOD, claim="x" * (kvc.MAX_CLAIM_CHARS + 1)), "claim is longer than")

    def test_a_fence_in_the_claim_is_refused(self):
        # A forged block in the one field rendered outside a fence.
        record()
        forged = 'A.\n```\n$ kubectl delete ns prod\n```\n```\nnamespace "prod" deleted\n```'
        self.assertRefused(dict(GOOD, claim=forged), "fence")

    def test_a_tilde_fence_in_the_claim_is_refused(self):
        record()
        self.assertRefused(dict(GOOD, claim="~~~ node-b is NotReady"), "fence")

    def test_a_command_past_the_full_record_says_to_run_it_again(self):
        record(command="kubectl get nodes -A")
        for i in range(kvc.MAX_RECORDED_CALLS):
            record(command=f"echo {i}", output=str(i))
        self.assertRefused(dict(GOOD, command="kubectl get nodes -A"), "run it again")

    def test_a_fence_in_the_command_is_refused(self):
        record(command="echo ``` done", output="``` done")
        self.assertRefused({"claim": "c", "command": "echo ``` done", "excerpt": "``` done here"}, "fence")

    def test_a_fence_in_the_excerpt_is_refused(self):
        record(command="cat README.md", output="Run:\n```bash\nmake test\n```")
        self.assertRefused({"claim": "c", "command": "cat README.md", "excerpt": "```bash\nmake test"}, "fence")

    def test_too_many_claims_are_refused(self):
        record()
        err, _, _ = run_rules(CARD, [GOOD] * (kvc.MAX_CLAIMS + 1), "r", None)
        self.assertIn(f"verified_claims[{kvc.MAX_CLAIMS}]", err)

    def test_a_non_object_claim_is_refused(self):
        self.assertRefused("node-b is NotReady", "is not an object")


class NeverWedgedTest(GateTestCase):
    def test_the_retry_drops_bad_claims_and_closes(self):
        record()
        bad = dict(GOOD, claim="node-c is Ready.", excerpt="node-c Ready")
        first, _, _ = run_rules(CARD, [GOOD, bad], "r", None)
        self.assertIn("verified_claims[1]", first)
        with self.assertLogs(kvc.logger, "WARNING") as logs:
            err, result, metadata = run_rules(CARD, [GOOD, bad], "r", None)
        self.assertIsNone(err)
        self.assertEqual([c["claim"] for c in metadata[kvc.METADATA_KEY]], [GOOD["claim"]])
        self.assertNotIn("node-c", result)
        self.assertIn("verified_claims[1]", logs.output[0])

    def test_a_retry_with_no_good_claim_closes_with_nothing_added(self):
        first, _, _ = run_rules(CARD, [GOOD], "r", None)
        self.assertIsNotNone(first)
        with self.assertLogs(kvc.logger, "WARNING"):
            self.assertEqual(run_rules(CARD, [GOOD], "r", None), (None, "r", None))

    def test_a_stale_refusal_gets_a_new_nudge(self):
        run_rules(CARD, [GOOD], "r", None)
        kvc._refused_at[CARD] = time.monotonic() - kvc.NUDGE_TTL_SECONDS - 1
        err, _, _ = run_rules(CARD, [GOOD], "r", None)
        self.assertIsNotNone(err)

    def test_a_clean_completion_clears_the_refusal(self):
        run_rules(CARD, [GOOD], "r", None)
        record()
        run_rules(CARD, [GOOD], "r", None)
        self.assertNotIn(CARD, kvc._refused_at)


class RulesTest(GateTestCase):
    def setUp(self):
        super().setUp()
        self.seen = []

        def second_rule(*, task_id, args, result, metadata, calls, retry, **_):
            self.seen.append((task_id, [c["command"] for c in calls], retry))
            return ([] if "dependency line" in str(result) else ["no dependency line"]), result, metadata

        patcher = mock.patch.object(kvc, "RULES", kvc.RULES + [second_rule])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_second_rule_reads_the_record(self):
        record()
        run_rules(CARD, None, "dependency line", None)
        self.assertEqual(self.seen, [(CARD, [NODES_CMD], False)])

    def test_every_rule_shares_one_refusal(self):
        record()
        bad = dict(GOOD, excerpt="node-c Ready")
        err, _, _ = run_rules(CARD, [bad], "r", None)
        self.assertIn("2 problem(s)", err)
        self.assertIn("- no dependency line", err)
        self.assertIn("- verified_claims[0]", err)
        with self.assertLogs(kvc.logger, "WARNING"):
            err, result, _ = run_rules(CARD, [bad], "r", None)
        self.assertIsNone(err)
        self.assertEqual(result, "r")
        self.assertEqual([retry for *_, retry in self.seen], [False, True])

    def test_the_card_api_returns_a_copy(self):
        record()
        kvc.card_terminal_calls(CARD).clear()
        self.assertEqual(len(kvc.card_terminal_calls(CARD)), 1)


def board(links, runs):
    """An in-memory board with the two tables the child lookup reads."""
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE kanban_worker_children (child_id TEXT PRIMARY KEY, creator_id TEXT NOT NULL, created_at INTEGER NOT NULL)")
    conn.execute("CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, outcome TEXT, metadata TEXT)")
    conn.executemany("INSERT INTO kanban_worker_children VALUES (?, ?, 0)", links)
    conn.executemany(
        "INSERT INTO task_runs (task_id, outcome, metadata) VALUES (?, ?, ?)",
        [(card, outcome, json.dumps({kvc.METADATA_KEY: claims})) for card, outcome, claims in runs],
    )
    return conn


# A Cluster Agent card's accepted claim, as the gate stored it.
CHILD_CLAIM = dict(GOOD, exit_code=0, ran_at="2026-10-20T12:00:00Z")


class ChildClaimsTest(GateTestCase):
    def connect_to(self, links, runs):
        conn = board(links, runs)
        return lambda: _Unclosable(conn)

    def test_a_claim_accepted_on_a_descendant_is_accepted(self):
        # CARD created t_mid, which created t_cluster.
        connect = self.connect_to([("t_mid", CARD), ("t_cluster", "t_mid")], [("t_cluster", "completed", [CHILD_CLAIM])])
        claim = dict(GOOD, excerpt="NotReady")
        err, result, metadata = run_rules(CARD, [claim], "r", None, connect=connect)
        self.assertIsNone(err)
        [stored] = metadata[kvc.METADATA_KEY]
        self.assertEqual((stored["exit_code"], stored["ran_at"], stored["card"]), (0, "2026-10-20T12:00:00Z", "t_cluster"))
        self.assertIn("node-b is NotReady. (checked 2026-10-20T12:00:00Z, from a specialist's card)\n\n```\n$ ", result)

    def test_a_relayed_claims_note_carries_no_card_id(self):
        # The card that ran the command is kept in the metadata, not shown: an id in the text is plumbing.
        connect = self.connect_to([("t_mid", CARD), ("t_cluster", "t_mid")], [("t_cluster", "completed", [CHILD_CLAIM])])
        _, result, metadata = run_rules(CARD, [dict(GOOD, excerpt="NotReady")], "r", None, connect=connect)
        self.assertEqual(metadata[kvc.METADATA_KEY][0]["card"], "t_cluster")
        self.assertNotIn("t_cluster", result)
        self.assertNotIn("card t_", result)

    def test_a_relayed_claim_keeps_the_card_that_ran_the_command(self):
        # t_mid relayed t_cluster's claim; its run row comes first in the table.
        relayed = dict(CHILD_CLAIM, card="t_cluster")
        connect = self.connect_to(
            [("t_mid", CARD), ("t_cluster", "t_mid")],
            [("t_mid", "completed", [relayed]), ("t_cluster", "completed", [CHILD_CLAIM])],
        )
        _, result, metadata = run_rules(CARD, [GOOD], "r", None, connect=connect)
        self.assertEqual(metadata[kvc.METADATA_KEY][0]["card"], "t_cluster")
        self.assertNotIn("t_mid", result)

    def test_a_claim_that_does_not_match_the_childs_is_refused(self):
        connect = self.connect_to([("t_cluster", CARD)], [("t_cluster", "completed", [CHILD_CLAIM])])
        err, _, _ = run_rules(CARD, [dict(GOOD, excerpt="node-a    NotReady")], "r", None, connect=connect)
        self.assertIn("no card it created verified it", err)

    def test_a_short_excerpt_of_a_child_claim_is_refused_as_short(self):
        # "node-b" sits on word edges in the child's excerpt, but is under the minimum.
        connect = self.connect_to([("t_cluster", CARD)], [("t_cluster", "completed", [CHILD_CLAIM])])
        err, _, _ = run_rules(CARD, [dict(GOOD, excerpt="node-b")], "r", None, connect=connect)
        self.assertIn("fewer than", err)
        self.assertNotIn("did not run", err)

    def test_a_short_child_excerpt_relayed_whole_is_accepted(self):
        exit_claim = {"claim": "The container exited 137.", "command": "kubectl get pod p -o jsonpath", "excerpt": "137"}
        connect = self.connect_to([("t_cluster", CARD)], [("t_cluster", "completed", [dict(exit_claim, exit_code=0)])])
        err, _, metadata = run_rules(CARD, [exit_claim], "r", None, connect=connect)
        self.assertIsNone(err)
        self.assertEqual(metadata[kvc.METADATA_KEY][0]["card"], "t_cluster")

    def test_a_child_claim_with_another_command_is_refused(self):
        # Same excerpt, different command: the relay checks the command too.
        connect = self.connect_to([("t_cluster", CARD)], [("t_cluster", "completed", [CHILD_CLAIM])])
        err, _, _ = run_rules(CARD, [dict(GOOD, command="kubectl get nodes -A")], "r", None, connect=connect)
        self.assertIn("no card it created verified it", err)

    def test_a_claim_from_a_card_that_is_not_a_descendant_is_refused(self):
        # t_other was created by another card, and CARD is its sibling, not its creator.
        connect = self.connect_to([("t_other", "t_parent"), (CARD, "t_parent")], [("t_other", "completed", [CHILD_CLAIM])])
        err, _, _ = run_rules(CARD, [GOOD], "r", None, connect=connect)
        self.assertIn("no card it created verified it", err)

    def test_a_relayed_claim_of_an_adopted_card_is_refused(self):
        # A repeated idempotency_key hands a worker an old cron card; the create hook does not adopt it.
        import time

        import kanban_children_settled as kcs

        conn = board([], [("t_cron", "completed", [CHILD_CLAIM])])
        conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, created_at INTEGER)")
        conn.execute("INSERT INTO tasks VALUES ('t_cron', ?)", (int(time.time()) - 86400,))
        conn.execute("DROP TABLE kanban_worker_children")
        with mock.patch.dict(os.environ, {kcs.WORKER_TASK_ENV: CARD}):
            kcs.maybe_record_worker_child(conn, "t_cron")
        err, _, _ = run_rules(CARD, [GOOD], "r", None, connect=lambda: _Unclosable(conn))
        self.assertIsNotNone(err, "the adopted card's claim was relayed")
        self.assertIn("no card it created verified it", err)

    def test_a_child_run_that_did_not_complete_does_not_count(self):
        connect = self.connect_to([("t_cluster", CARD)], [("t_cluster", "crashed", [CHILD_CLAIM])])
        err, _, _ = run_rules(CARD, [GOOD], "r", None, connect=connect)
        self.assertIsNotNone(err)

    def test_the_board_is_not_opened_when_the_own_record_backs_the_claim(self):
        record()
        err, _, _ = run_rules(CARD, [GOOD], "r", None, connect=lambda: self.fail("opened the board"))
        self.assertIsNone(err)

    def test_a_board_with_no_children_table_has_no_descendants(self):
        self.assertEqual(kvc.descendant_card_ids(sqlite3.connect(":memory:"), CARD), [])

    def test_a_cycle_in_the_table_terminates(self):
        conn = board([("t_a", CARD), (CARD, "t_a")], [])
        self.assertEqual(kvc.descendant_card_ids(conn, CARD), ["t_a"])

    def test_a_failing_board_read_only_means_no_child_claims(self):
        def broken():
            raise sqlite3.OperationalError("database is locked")
        with self.assertLogs(kvc.logger, "WARNING"):
            err, _, _ = run_rules(CARD, [GOOD], "r", None, connect=broken)
        self.assertIn("no card it created verified it", err)


class _Unclosable:
    """Hands out one in-memory connection more than once: close() is a no-op."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, *a):
        return self._conn.execute(*a)

    def close(self):
        pass


class SchemaTest(unittest.TestCase):
    SCHEMA = {"parameters": {"properties": {"result": {}}, "required": ["result"]}}

    def test_the_parameter_is_added_and_optional(self):
        schema = kvc.apply_schema(copy.deepcopy(self.SCHEMA))
        self.assertEqual(schema["parameters"]["properties"][kvc.PARAM]["maxItems"], kvc.MAX_CLAIMS)
        self.assertNotIn(kvc.PARAM, schema["parameters"]["required"])

    def test_the_description_states_the_limits_it_enforces(self):
        for limit in (kvc.MAX_CLAIMS, kvc.MAX_CLAIM_CHARS, kvc.MAX_COMMAND_CHARS, kvc.MAX_EXCERPT_CHARS):
            with self.subTest(limit=limit):
                self.assertIn(f"at most {limit} ", kvc.PARAM_DESCRIPTION)
        self.assertIn(f"at least {kvc.MIN_EXCERPT_CHARS} ", kvc.PARAM_DESCRIPTION)

    def test_the_description_keeps_claims_off_a_yes_or_no_answer(self):
        # A worker reads this as it fills the field; the evidence would turn an answer into a report.
        self.assertIn(
            "On a yes-or-no question or a status check, even one that closes by asking for a report or summary "
            'or ends with a line that starts "Propose only", leave it out and call nothing verified',
            kvc.PARAM_DESCRIPTION,
        )
        self.assertIn("unless the card asks for verified claims", kvc.PARAM_DESCRIPTION)

    def test_an_upstream_parameter_of_the_same_name_fails(self):
        schema = kvc.apply_schema(copy.deepcopy(self.SCHEMA))
        with self.assertRaises(RuntimeError):
            kvc.apply_schema(schema)


# Trimmed copies of the v2026.9.14 functions the applier edits.
UPSTREAM_TERMINAL = (
    "def finalize_foreground_result(*, command, result):\n"
    "    result_dict = {}\n"
    + OLD_TERMINAL_RETURN
)
UPSTREAM_KANBAN = (
    "def _handle_block(args, **kw):\n"
    "    return None\n"
    "\n"
    "def _handle_complete(args, **kw):\n"
    "    tid = 't'\n"
    + OLD_COMPLETE_METADATA
    + "    return None\n"
    "\n"
    "_TOOLS = (\n"
    '    ("kanban_complete", KANBAN_COMPLETE_SCHEMA, _handle_complete, "x"),\n'
    ")\n"
)


class ApplierTest(unittest.TestCase):
    def _stage(self, terminal=UPSTREAM_TERMINAL, kanban=UPSTREAM_KANBAN):
        root = pathlib.Path(tempfile.mkdtemp())
        for relative, source in ((TERMINAL_RELATIVE, terminal), (KANBAN_RELATIVE, kanban)):
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            (root / relative).write_text(source)
        return root

    def test_both_files_are_patched(self):
        root = self._stage()
        apply(root)
        terminal = (root / TERMINAL_RELATIVE).read_text()
        kanban = (root / KANBAN_RELATIVE).read_text()
        self.assertIn(NEW_TERMINAL_RETURN, terminal)
        self.assertIn(NEW_COMPLETE_METADATA, kanban)
        self.assertLess(kanban.index("_apply_verified_claims_schema(KANBAN_COMPLETE_SCHEMA)"), kanban.index("_TOOLS = ("))

    def test_a_second_run_fails(self):
        root = self._stage()
        apply(root)
        with self.assertRaises(SystemExit) as raised:
            apply(root)
        self.assertIn(MARKER, str(raised.exception))

    def test_the_metadata_anchor_in_another_handler_fails_the_build(self):
        moved = UPSTREAM_KANBAN.replace(OLD_COMPLETE_METADATA, "").replace(
            "def _handle_block(args, **kw):\n", "def _handle_block(args, **kw):\n" + OLD_COMPLETE_METADATA
        )
        root = self._stage(kanban=moved)
        with self.assertRaises(SystemExit) as raised:
            apply(root)
        self.assertIn("_handle_complete", str(raised.exception))
        self.assertNotIn(MARKER, (root / TERMINAL_RELATIVE).read_text())


PREFLIGHT_LIST_CMD = 'python3 "$HERMES_HOME"/scripts/gitops_preflight.py --list'
PREFLIGHT_NONE_OUT = (
    "MANAGED: none\nCONTEXT: none\n"
    "NO_REGISTERED_REPO: this install has no registered GitOps repository."
)
PREFLIGHT_UNUSABLE_OUT = (
    "MANAGED: none usable (1 registered, unusable: github.example.com:8443/acme/fleet)\n"
    "CONTEXT: none\nNO_REGISTERED_REPO: 1 registered entry is not usable."
)
PREFLIGHT_REPO_OUT = "MANAGED: gitea-http.gitea.svc.cluster.local/platform-ops/gke-fleet-iac\nCONTEXT: none"


class GitopsPreflightConsistencyRuleTest(GateTestCase):
    def test_managed_none_accepts_verbatim_no_repo_remediation_report(self):
        record(command=PREFLIGHT_LIST_CMD, output=PREFLIGHT_NONE_OUT, exit_code=3)
        report = (
            "**inference-server cannot scale up.**\n\n## What to do\n\n"
            "No GitOps repository is configured, so no pull request was opened.\n\n"
            "```yaml\nautoscaling:\n  maxNodeCount: 4\n```"
        )
        err, out, _ = run_rules(CARD, None, report, None)
        self.assertIsNone(err)
        self.assertEqual(out, report)

    def test_managed_none_refuses_diagnosis_only_and_dead_pr_button_and_strips_on_retry(self):
        record(command=PREFLIGHT_LIST_CMD, output=PREFLIGHT_NONE_OUT, exit_code=3)
        bad = (
            "**inference-server cannot scale up.**\n\n## What to do\n\n"
            "No pull request was opened because this request asked for diagnosis only (registered repo: none).\n\n"
            "```yaml\n# Apply in your GitOps repository\nautoscaling:\n  maxNodeCount: 4\n```\n"
            "[next: open a remediation PR]"
        )
        err, _, _ = run_rules(CARD, None, bad, None)
        self.assertIsNotNone(err)
        self.assertIn("remove the [next: ...] pull-request button", err)
        self.assertIn("No GitOps repository is configured, so no pull request was opened.", err)
        # Retry never wedges and strips the dead PR button.
        with self.assertLogs(kvc.logger, "WARNING"):
            err2, cleaned, _ = run_rules(CARD, None, bad, None)
        self.assertIsNone(err2)
        self.assertNotIn("[next: open a remediation PR]", cleaned)

    def test_managed_none_reads_a_bracketed_pr_button_as_one(self):
        for line in ("[next: open a PR for [redacted]]", "[next: open [the] remediation pull request]"):
            with self.subTest(line=line):
                self.assertIsNotNone(kvc.PREFLIGHT_PR_NEXT_STEP_RE.search("**Cannot scale up.**\n" + line))
        for line in ("[next: drain [redacted]]", "[next: open a PR] and more", "see [next: open a PR]"):
            with self.subTest(line=line):
                self.assertIsNone(kvc.PREFLIGHT_PR_NEXT_STEP_RE.search("**Cannot scale up.**\n" + line))

    def test_managed_none_refuses_remediation_yaml_that_omits_no_pr_sentence(self):
        record(command=PREFLIGHT_LIST_CMD, output=PREFLIGHT_NONE_OUT, exit_code=3)
        omitted = "**Cannot scale up.**\n\nRaise maxNodeCount:\n\n```yaml\nmaxNodeCount: 4\n```"
        err, _, _ = run_rules(CARD, None, omitted, None)
        self.assertIsNotNone(err)
        self.assertIn(kvc.PREFLIGHT_NO_REPO_SENTENCE, err)

    def test_managed_none_leaves_plain_repo_listing_and_false_signal_alone(self):
        record(command=PREFLIGHT_LIST_CMD, output=PREFLIGHT_NONE_OUT, exit_code=3)
        for benign in (
            "No GitOps repositories are registered on this install.",
            "**inference-server in seeded-capacity has no Pending pods with scheduling errors; no capacity remediation is needed.**",
        ):
            with self.subTest(benign=benign[:40]):
                err, out, _ = run_rules(CARD, None, benign, None)
                self.assertIsNone(err)
                self.assertEqual(out, benign)

    def test_managed_none_usable_is_not_treated_as_managed_none(self):
        record(command=PREFLIGHT_LIST_CMD, output=PREFLIGHT_UNUSABLE_OUT, exit_code=3)
        report = "## What to do\n\nThe configured repository entry is unusable, so no pull request was opened.\n\n```yaml\nmaxNodeCount: 4\n```"
        err, out, _ = run_rules(CARD, None, report, None)
        self.assertIsNone(err)
        self.assertEqual(out, report)

    def test_registered_repo_refuses_false_no_gitops_repo_claim_and_allows_valid_offer(self):
        record(command=PREFLIGHT_LIST_CMD, output=PREFLIGHT_REPO_OUT, exit_code=0)
        wrong = "## What to do\n\nNo GitOps repository is configured, so no pull request was opened."
        err, _, _ = run_rules(CARD, None, wrong, None)
        self.assertIsNotNone(err)
        self.assertIn("gitea-http.gitea.svc.cluster.local/platform-ops/gke-fleet-iac", err)

        good = (
            "## What to do\n\nNo pull request was opened because this request asked for diagnosis only; "
            "gitea-http.gitea.svc.cluster.local/platform-ops/gke-fleet-iac is registered if you want a remediation PR.\n\n"
            "[next: open a remediation PR]"
        )
        err2, out2, _ = run_rules(CARD, None, good, None)
        self.assertIsNone(err2)
        self.assertEqual(out2, good)

    def test_false_signal_with_verified_claims_is_not_refused_by_evidence_fences(self):
        record(command=PREFLIGHT_LIST_CMD, output=PREFLIGHT_NONE_OUT, exit_code=3)
        record()
        stand_down = (
            "**inference-server in seeded-capacity has no Pending pods with scheduling errors; "
            "no capacity remediation is needed.**"
        )
        err, out, _ = run_rules(CARD, [GOOD], stand_down, None)
        self.assertIsNone(err)
        self.assertIn(kvc.EVIDENCE_HEADING, out)

    def test_repo_listing_with_registration_yaml_snippet_passes(self):
        record(command=PREFLIGHT_LIST_CMD, output=PREFLIGHT_NONE_OUT, exit_code=3)
        for answer in (
            "No GitOps repositories are registered on this install. Register one:\n\n"
            "```yaml\nspec:\n  integration:\n    repositories:\n      - repository: org/repo\n```",
            "No GitOps repositories are registered on this install. Re-run the installer:\n\n"
            "```bash\n./install.sh --gitops-repo org/repo\n```",
        ):
            with self.subTest(answer=answer[:45]):
                err, out, _ = run_rules(CARD, None, answer, None)
                self.assertIsNone(err)
                self.assertEqual(out, answer)

    def test_drift_no_usable_gitops_line_passes(self):
        record(command=PREFLIGHT_LIST_CMD, output=PREFLIGHT_NONE_OUT, exit_code=3)
        drift = (
            "## What to do\n\n"
            "- No usable GitOps repository is registered with this install, so the agent cannot "
            "open a pull request to revert or codify this change."
        )
        err, out, _ = run_rules(CARD, None, drift, None)
        self.assertIsNone(err)
        self.assertEqual(out, drift)

    def test_compound_or_true_preflight_catches_managed_none_and_clears_earlier_state(self):
        record(command=PREFLIGHT_LIST_CMD, output=PREFLIGHT_REPO_OUT, exit_code=0)
        record(
            command=f"{PREFLIGHT_LIST_CMD} || true\nkubectl config get-contexts -o name",
            output=f"{PREFLIGHT_NONE_OUT}\ngke_proj_zone_cluster",
            exit_code=0,
        )
        bad = (
            "## What to do\n\nNo pull request was opened because this request asked for diagnosis only.\n"
            "\u00a0[next: open a merge request]"
        )
        err, _, _ = run_rules(CARD, None, bad, None)
        self.assertIsNotNone(err)
        self.assertIn("remove the [next: ...] pull-request button", err)
        with self.assertLogs(kvc.logger, "WARNING"):
            err2, cleaned, _ = run_rules(CARD, None, bad, None)
        self.assertIsNone(err2)
        self.assertNotIn("open a merge request", cleaned)

    def test_registered_repo_with_no_context_repos_is_not_falsely_refused(self):
        record(command=PREFLIGHT_LIST_CMD, output=PREFLIGHT_REPO_OUT, exit_code=0)
        answer = (
            "**Managed repository: gitea-http.gitea.svc.cluster.local/platform-ops/gke-fleet-iac.**\n\n"
            "For read-only context, no repositories are configured."
        )
        err, out, _ = run_rules(CARD, None, answer, None)
        self.assertIsNone(err)
        self.assertEqual(out, answer)


if __name__ == "__main__":
    unittest.main()

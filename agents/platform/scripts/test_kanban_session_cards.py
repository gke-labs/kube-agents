"""The bridge's card wait read: `kanban_session_cards.py` and `POST /v1/kanban/session-cards`.

The query replaced an inline script the Hermes bridge ran itself; the bridge's
own tests (`a2a/hermes-bridge/kanban_test.go`) read fixture boards through this
module too. These cover what the module answers on each schema the script
tolerated, and what the endpoint says when the board is absent or unreadable.

Imports the sibling module's harness (temp database, API key, the mcp stub) so
this file needs none of its own.
"""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_session_kv_server as harness  # noqa: F401  (database path, mcp stub)

import kanban_session_cards
import session_kv_server
from test_session_kv_server import API_KEY, AUTH_HEADERS

SINCE = 1_800_000_000
SESSION = "a2a-ctx-1"
ROUTE = "/v1/kanban/session-cards"

CURRENT_SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, assignee TEXT, creator_session_id TEXT,
  result TEXT, last_failure_error TEXT, created_at REAL, updated_at REAL, parent_id TEXT);
CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, summary TEXT, error TEXT, session_id TEXT,
  verdict TEXT, metadata TEXT);
CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id TEXT, kind TEXT, payload TEXT);
"""
# A board from before the creator, failure, assignee and updated_at columns, and
# before runs recorded a verdict or metadata.
OLD_SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, session_id TEXT, result TEXT, created_at REAL);
CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, summary TEXT, error TEXT, worker_session_id TEXT);
"""
NOT_A_DATABASE = b"this is not a sqlite database, whatever its name says\n" * 8


def _card(conn, card_id, status, session=SESSION, created=SINCE + 10, updated=None, result="", err="", title=None):
    conn.execute(
        "INSERT INTO tasks (id, title, status, assignee, creator_session_id, result, last_failure_error,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            card_id,
            title or f"card {card_id}",
            status,
            "cluster-diagnostics",
            session,
            result,
            err,
            created,
            created if updated is None else updated,
        ),
    )


def _run(conn, card_id, summary="", error="", worker="", verdict="", metadata=""):
    conn.execute(
        "INSERT INTO task_runs (task_id, summary, error, session_id, verdict, metadata) VALUES (?,?,?,?,?,?)",
        (card_id, summary, error, worker, verdict, metadata),
    )


def _event(conn, card_id, kind, payload=""):
    conn.execute("INSERT INTO task_events (task_id, kind, payload) VALUES (?,?,?)", (card_id, kind, payload))


class _BoardCase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.board = Path(self._tmpdir.name) / "kanban.db"

    def build(self, schema=CURRENT_SCHEMA):
        conn = sqlite3.connect(self.board)
        conn.executescript(schema)
        self.addCleanup(conn.close)
        return conn

    def read(self, session=SESSION, since=SINCE, tracked=()):
        with closing(kanban_session_cards.open_board(str(self.board))) as conn:
            return kanban_session_cards.session_cards(conn, session, since, tracked)

    def by_id(self, **kwargs):
        return {card["id"]: card for card in self.read(**kwargs)}


class SessionCardsTest(_BoardCase):
    def test_reads_the_sessions_cards_of_this_turn_oldest_first(self):
        conn = self.build()
        _card(conn, "t_b", "running", created=SINCE + 11)
        _card(conn, "t_a", "done", created=SINCE + 10, result="All nodes Ready.")
        _card(conn, "t_other", "done", session="a2a-ctx-2")
        _card(conn, "t_old", "done", created=SINCE - 100)
        _card(conn, "t_worker", "running", session="worker-9")
        conn.commit()
        self.assertEqual([card["id"] for card in self.read()], ["t_a", "t_b"])
        self.assertEqual(
            self.read()[0],
            {
                "id": "t_a",
                "title": "card t_a",
                "status": "done",
                "assignee": "cluster-diagnostics",
                "session_id": SESSION,
                "result": "All nodes Ready.",
                "err": "",
            },
        )

    def test_an_older_card_is_read_when_updated_in_the_turn_or_tracked(self):
        conn = self.build()
        _card(conn, "t_touched", "done", created=SINCE - 100, updated=SINCE + 5)
        _card(conn, "t_tracked", "done", created=SINCE - 100)
        _card(conn, "t_stale", "running", created=SINCE - 100)
        conn.commit()
        self.assertEqual(set(self.by_id()), {"t_touched"})
        self.assertEqual(set(self.by_id(tracked=["t_tracked", ""])), {"t_touched", "t_tracked"})

    def test_a_tracked_id_of_another_session_is_not_read(self):
        conn = self.build()
        _card(conn, "t_other", "done", session="a2a-ctx-2", created=SINCE - 100)
        conn.commit()
        self.assertEqual(self.read(tracked=["t_other"]), [])

    def test_the_wildcard_reads_every_bus_session_and_keeps_unsettled_cards(self):
        conn = self.build()
        _card(conn, "t_mine", "done")
        _card(conn, "t_other", "done", session="a2a-ctx-2")
        _card(conn, "t_old_running", "running", created=SINCE - 100)
        _card(conn, "t_old_done", "done", created=SINCE - 100)
        _card(conn, "t_worker", "running", session="worker-9")
        conn.commit()
        self.assertEqual(
            set(self.by_id(session=kanban_session_cards.ALL_SESSIONS)), {"t_mine", "t_other", "t_old_running"}
        )

    def test_the_newest_run_fills_result_error_worker_and_verdict(self):
        conn = self.build()
        _card(conn, "t_meta", "done", result="kept")
        _run(conn, "t_meta", summary="older", worker="w-old", verdict="failed")
        _run(conn, "t_meta", summary="ignored", metadata='{"health_status": "healthy", "worker_session_id": "w-meta"}')
        _card(conn, "t_failed", "failed", err="")
        _run(conn, "t_failed", summary="could not reach", error="boom", worker="w-1", verdict="failed")
        _card(conn, "t_norun", "running")
        conn.commit()
        cards = self.by_id()
        self.assertEqual(
            (cards["t_meta"]["result"], cards["t_meta"]["verdict"], cards["t_meta"]["worker_session_id"]),
            ("kept", "healthy", "w-meta"),
        )
        self.assertEqual(
            {k: cards["t_failed"][k] for k in ("result", "err", "worker_session_id", "verdict")},
            {"result": "could not reach", "err": "boom", "worker_session_id": "w-1", "verdict": "failed"},
        )
        self.assertNotIn("verdict", cards["t_norun"])
        self.assertNotIn("worker_session_id", cards["t_norun"])

    def test_metadata_that_is_not_json_keeps_what_the_run_already_gave(self):
        conn = self.build()
        _card(conn, "t_bad", "done")
        _run(conn, "t_bad", summary="the summary", worker="w-1", metadata="{not json")
        conn.commit()
        card = self.by_id()["t_bad"]
        self.assertEqual((card["result"], card["worker_session_id"]), ("the summary", "w-1"))
        self.assertNotIn("verdict", card)

    def test_a_blocked_card_carries_its_newest_block_event(self):
        conn = self.build()
        _card(conn, "t_blocked", "blocked")
        _event(conn, "t_blocked", "blocked", '{"question": "first?"}')
        _event(conn, "t_blocked", "unblocked")
        _event(conn, "t_blocked", "blocked", '{"question": "Approve the rollout?"}')
        _card(conn, "t_unblocked", "blocked")
        _event(conn, "t_unblocked", "blocked", '{"question": "stale"}')
        _event(conn, "t_unblocked", "unblocked")
        _card(conn, "t_gave_up", "blocked")
        _event(conn, "t_gave_up", "gave_up", "out of retries")
        _card(conn, "t_done", "done")
        _event(conn, "t_done", "blocked", '{"question": "answered long ago"}')
        conn.commit()
        cards = self.by_id()
        self.assertEqual(
            (cards["t_blocked"]["block_payload"], cards["t_blocked"]["block_event_id"]),
            ('{"question": "Approve the rollout?"}', 3),
        )
        self.assertNotIn("block_payload", cards["t_unblocked"])
        self.assertEqual(
            (cards["t_gave_up"]["status"], cards["t_gave_up"]["block_payload"]), ("gave_up", "out of retries")
        )
        self.assertNotIn("block_payload", cards["t_done"])

    def test_an_older_schema_is_read_without_the_columns_it_lacks(self):
        conn = self.build(OLD_SCHEMA)
        conn.execute(
            "INSERT INTO tasks (id, title, status, session_id, result, created_at) VALUES (?,?,?,?,?,?)",
            ("t_1", "old card", "done", SESSION, "", SINCE + 1),
        )
        conn.execute(
            "INSERT INTO task_runs (task_id, summary, error, worker_session_id) VALUES (?,?,?,?)",
            ("t_1", "from the run", "", "w-old"),
        )
        conn.commit()
        self.assertEqual(
            self.read(),
            [
                {
                    "id": "t_1",
                    "title": "old card",
                    "status": "done",
                    "assignee": "",
                    "session_id": SESSION,
                    "result": "from the run",
                    "err": "",
                    "worker_session_id": "w-old",
                }
            ],
        )

    def test_a_board_without_run_or_event_tables_still_answers_its_cards(self):
        conn = self.build(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, session_id TEXT,"
            " result TEXT, created_at REAL);"
        )
        conn.execute(
            "INSERT INTO tasks (id, title, status, session_id, result, created_at) VALUES (?,?,?,?,?,?)",
            ("t_1", "bare", "running", SESSION, None, SINCE + 1),
        )
        conn.commit()
        self.assertEqual([card["id"] for card in self.read()], ["t_1"])

    def test_a_board_without_a_tasks_table_raises(self):
        self.build("CREATE TABLE other (id TEXT);")
        with self.assertRaises(sqlite3.Error):
            self.read()

    def test_a_file_that_is_not_a_database_raises(self):
        self.board.write_bytes(NOT_A_DATABASE)
        with self.assertRaises(sqlite3.Error):
            self.read()

    def test_an_absent_board_cannot_be_opened(self):
        with self.assertRaises(sqlite3.OperationalError):
            self.read()

    def test_the_board_is_opened_read_only(self):
        self.build()
        with closing(kanban_session_cards.open_board(str(self.board))) as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO tasks (id) VALUES ('t_written')")


class SessionCardsRouteTest(_BoardCase):
    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient

        patcher = patch.object(session_kv_server, "KANBAN_DB_PATH", str(self.board))
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ["SESSION_KV_API_KEY"] = API_KEY
        self.addCleanup(lambda: os.environ.pop("SESSION_KV_API_KEY", None))
        self.client = TestClient(session_kv_server.app, headers=AUTH_HEADERS)

    def post(self, **body):
        return self.client.post(ROUTE, json=body)

    def test_answers_the_sessions_cards(self):
        conn = self.build()
        _card(conn, "t_a", "done", result="All nodes Ready.")
        _card(conn, "t_old", "done", created=SINCE - 100)
        _card(conn, "t_other", "done", session="a2a-ctx-2")
        conn.commit()
        resp = self.post(session_id=SESSION, since=SINCE, tracked=["t_old"])
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertIs(body["board"], True)
        self.assertEqual([card["id"] for card in body["cards"]], ["t_old", "t_a"])
        self.assertEqual(body["cards"][1]["result"], "All nodes Ready.")

    def test_no_board_yet_is_said_not_drawn_as_an_empty_one(self):
        resp = self.post(session_id=SESSION, since=SINCE)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json(), {"board": False, "cards": []})

    def test_an_unreadable_board_is_a_503_whose_cause_is_logged_not_answered(self):
        self.board.write_bytes(NOT_A_DATABASE)
        with self.assertLogs(kanban_session_cards.logger, level="WARNING") as logged:
            resp = self.post(session_id=SESSION, since=SINCE)
        self.assertEqual(resp.status_code, 503, resp.text)
        # The answer is the module's fixed text: nothing of the exception leaves the pod.
        self.assertEqual(resp.json(), {"detail": kanban_session_cards.DETAIL_UNREADABLE})
        self.assertNotIn("not a database", resp.text)
        self.assertNotIn(str(self.board), resp.text)
        self.assertIn("file is not a database", "\n".join(logged.output))

    def test_a_board_without_a_tasks_table_is_a_503(self):
        self.build("CREATE TABLE other (id TEXT);")
        self.assertEqual(self.post(session_id=SESSION, since=SINCE).status_code, 503)

    def test_a_card_that_is_not_json_text_is_a_503(self):
        conn = self.build()
        _card(conn, "t_blob", "done", result=b"\xff\xfe raw bytes")
        conn.commit()
        self.assertEqual(self.post(session_id=SESSION, since=SINCE).status_code, 503)

    def test_a_request_without_a_session_is_refused(self):
        self.build()
        for body in ({}, {"session_id": ""}, {"session_id": 7}):
            self.assertEqual(self.client.post(ROUTE, json=body).status_code, 400, body)

    def test_every_sessions_cards_are_not_offered(self):
        conn = self.build()
        _card(conn, "t_mine", "done")
        _card(conn, "t_other", "done", session="a2a-ctx-2")
        conn.commit()
        resp = self.post(session_id=kanban_session_cards.ALL_SESSIONS, since=SINCE)
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertIn("one session", resp.json()["detail"])
        # The module still answers it for a caller that asks by name: the bridge's tests.
        status, payload = kanban_session_cards.answer(
            str(self.board), {"session_id": kanban_session_cards.ALL_SESSIONS, "since": SINCE}, allow_all_sessions=True
        )
        self.assertEqual((status, {card["id"] for card in payload["cards"]}), (200, {"t_mine", "t_other"}))

    def test_the_route_answers_what_the_module_answers(self):
        """The route adds nothing to `answer`: same body on 200, same detail and status otherwise."""
        conn = self.build()
        _card(conn, "t_a", "done", result="All nodes Ready.")
        conn.commit()
        for body in (
            {"session_id": SESSION, "since": SINCE, "tracked": ["t_x"]},
            {"session_id": ""},
            {"session_id": "a" * (kanban_session_cards.MAX_SESSION_ID_CHARS + 1)},
            {"session_id": kanban_session_cards.ALL_SESSIONS},
            {"session_id": SESSION, "tracked": "t_a"},
            {"session_id": SESSION, "tracked": ["t" * (kanban_session_cards.MAX_CARD_ID_CHARS + 1)]},
            {"session_id": SESSION, "since": "soon"},
            {"session_id": SESSION, "since": -1},
            {"session_id": SESSION, "since": True},
        ):
            status, payload = kanban_session_cards.answer(str(self.board), body)
            resp = self.client.post(ROUTE, json=body)
            self.assertEqual(resp.status_code, status, body)
            self.assertEqual(resp.json(), payload if status == 200 else {"detail": payload["detail"]}, body)
        self.board.write_bytes(NOT_A_DATABASE)
        status, payload = kanban_session_cards.answer(str(self.board), {"session_id": SESSION})
        resp = self.client.post(ROUTE, json={"session_id": SESSION})
        self.assertEqual((resp.status_code, resp.json()), (status, {"detail": payload["detail"]}))
        self.assertEqual(status, kanban_session_cards.STATUS_UNREADABLE)

    def test_a_since_that_is_not_a_finite_non_negative_number_is_refused(self):
        """A NaN binds as NULL and an infinity matches no row: either would answer a
        readable board without the session's new cards, so neither is read."""
        conn = self.build()
        _card(conn, "t_a", "done")
        conn.commit()
        for since in ("nan", "inf", "-inf", "Infinity", "soon", "1800000000", float("nan"), float("inf"),
                      float("-inf"), -1, -0.5, True, [SINCE], {"at": SINCE}, 10**400):
            with self.subTest(since=since):
                status, payload = kanban_session_cards.answer(str(self.board), {"session_id": SESSION, "since": since})
                self.assertEqual((status, payload), (400, {"detail": kanban_session_cards.DETAIL_SINCE}))
        # The bare tokens a JSON decoder lets through, as the route receives them.
        for token in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(token=token):
                resp = self.client.post(
                    ROUTE,
                    content=f'{{"session_id": "{SESSION}", "since": {token}}}',
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertEqual(resp.json(), {"detail": kanban_session_cards.DETAIL_SINCE})
        # What the bridge sends, and no since at all, are read.
        for since in (SINCE, float(SINCE), 0, None):
            with self.subTest(read=since):
                status, payload = kanban_session_cards.answer(str(self.board), {"session_id": SESSION, "since": since})
                self.assertEqual((status, [card["id"] for card in payload["cards"]]), (200, ["t_a"]))
        self.assertEqual(self.post(session_id=SESSION).status_code, 200)

    def test_a_session_id_or_tracked_list_out_of_bounds_is_refused(self):
        self.build()
        answer = kanban_session_cards.answer
        board = str(self.board)
        long_session = "a" * (kanban_session_cards.MAX_SESSION_ID_CHARS + 1)
        self.assertEqual(
            answer(board, {"session_id": long_session}), (400, {"detail": kanban_session_cards.DETAIL_SESSION_TOO_LONG})
        )
        self.assertEqual(answer(board, {"session_id": long_session[:-1]})[0], 200)
        for session_id in (None, "", 7, ["a2a-ctx-1"], True):
            with self.subTest(session_id=session_id):
                self.assertEqual(
                    answer(board, {"session_id": session_id}),
                    (400, {"detail": kanban_session_cards.DETAIL_SESSION_REQUIRED}),
                )
        too_many = ["t_1"] * (kanban_session_cards.MAX_TRACKED_IDS + 1)
        too_long = ["t" * (kanban_session_cards.MAX_CARD_ID_CHARS + 1)]
        for tracked in ("t_a", {"t_a": 1}, [1], [None], [["t_a"]], too_many, too_long, 0, False):
            with self.subTest(tracked=str(tracked)[:40]):
                self.assertEqual(
                    answer(board, {"session_id": SESSION, "tracked": tracked}),
                    (400, {"detail": kanban_session_cards.DETAIL_TRACKED}),
                )
        for tracked in (None, [], too_many[:-1], [too_long[0][:-1]], [""]):
            with self.subTest(read=str(tracked)[:40]):
                self.assertEqual(answer(board, {"session_id": SESSION, "tracked": tracked})[0], 200)
        resp = self.post(session_id=SESSION, tracked=too_many)
        self.assertEqual((resp.status_code, resp.json()), (400, {"detail": kanban_session_cards.DETAIL_TRACKED}))

    def test_a_run_table_whose_columns_cannot_be_read_still_answers_the_cards(self):
        conn = self.build()
        _card(conn, "t_a", "done", result="kept")
        _run(conn, "t_a", summary="from the run", worker="w-1")
        conn.commit()
        real = kanban_session_cards._columns

        def columns(conn, table):
            if table == "task_runs":
                raise sqlite3.OperationalError("database disk image is malformed")
            return real(conn, table)

        with patch.object(kanban_session_cards, "_columns", columns):
            cards = self.read()
        self.assertEqual([(card["id"], card["result"]) for card in cards], [("t_a", "kept")])
        self.assertNotIn("worker_session_id", cards[0])

    def test_a_request_that_is_not_an_object_is_refused_by_the_module(self):
        self.assertEqual(kanban_session_cards.answer(str(self.board), ["a2a-ctx-1"])[0], 400)

    def test_malformed_tracked_or_since_is_refused(self):
        self.build()
        self.assertEqual(self.post(session_id=SESSION, tracked="t_a").status_code, 400)
        self.assertEqual(self.post(session_id=SESSION, tracked=[1]).status_code, 400)
        self.assertEqual(self.post(session_id=SESSION, since="soon").status_code, 400)

    def test_the_route_needs_the_key(self):
        from fastapi.testclient import TestClient

        self.build()
        bare = TestClient(session_kv_server.app)
        self.assertIn(bare.post(ROUTE, json={"session_id": SESSION}).status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()

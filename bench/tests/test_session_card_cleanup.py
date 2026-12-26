# Copyright 2026 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""The planted-report run over the inject transport against a stub door: the
reply's ``replyTo`` and its handling as an opening, and the card cleanup by
the conversation's session (``KubeAgentsHarness._clean_session_cards``) that
follows it whatever the outcome (#8206).

These were covered through the relayed-report run until #8034 retired it; the
harness code they exercise is the planted path's too."""

from __future__ import annotations

import json
import threading
from collections.abc import Generator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from devops_bench.agents import AgentResult

from kube_agents_bench import board, harness, planted_report, worker_trajectory
from kube_agents_bench import inject_transport as inject

SERVER_POLL_INTERVAL = 0.01  # seconds (stdlib serve_forever default is 0.5)

PROMPT = f"""{planted_report.DIRECTIVE}
report: Scheduled capacity report. Node pool np-quartz-7 in seeded-a is at 92% allocatable CPU.
reply: Which pool did that report say was close to full, and at what share of its CPU?
fact1: np-quartz-7
fact2: 92%
"""
REPLY_TEXT = "Which pool did that report say was close to full, and at what share of its CPU?"

# The door's routes as a2a/gateway/inject.go serves them, per conversation: a
# POST to the eval-only plant route keeps a report under a root it returns; a
# POST to /inject mints a task and (here, at once) its marker, its answer post
# and its terminal; GET /conversations/<key> serves the entries after `after`,
# with a probe carrying the session record's contextId. As the gateway does on
# an inject conversation, a turn is under the kept report only when its POST
# names the report's root as its `replyTo`; a reply under no report answers
# without the facts.

TOKEN = "stub-inject-token"
RUN_ID = "run-plant"
CASE_ID = "case-plant"
REPETITION = "1"
CONVERSATION = "inject:" + inject.conversation_key(RUN_ID, CASE_ID, REPETITION)
ROOT = "plant-root-1"
REPLY_ANSWER = "The report named np-quartz-7, at 92% allocatable CPU."
NO_REPORT_ANSWER = "I don't have a report in front of me."


class _StubDoorHandler(BaseHTTPRequestHandler):
    server: _StubDoor

    def _respond(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self) -> bool:
        if self.headers.get(inject.AUTHORIZATION_HEADER, "") == inject.BEARER_PREFIX + TOKEN:
            return True
        self._respond(401, {"error": "the inject door requires a bearer token"})
        return False

    def do_POST(self) -> None:
        if not self._authorized():
            return
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        path = urlparse(self.path).path
        if path.endswith(inject.CANCEL_SUFFIX):
            self.server.cancels.append(request)
            self._respond(200, {"conversation": CONVERSATION, "entries": [], "cancelPublished": True})
            return
        with self.server.lock:
            if path.endswith(inject.PLANT_REPORT_SUFFIX):
                key = unquote(path[len(inject.CONVERSATIONS_PATH):-len(inject.PLANT_REPORT_SUFFIX)])
                # Keyed as a submission's conversation is, whichever form the path names.
                if not key.startswith("inject:"):
                    key = "inject:" + key
                self.server.kept[key] = ROOT
                # As the gateway's plant does (inject_plant.go, PostNotifyFrame): the
                # report lands in the transcript as a post marked report, under its
                # root, ahead of the reply, so a fold that took it for the answer shows.
                self.server._append(key, inject.ENTRY_POST, messageId="plant-1", text=str(request.get("text") or ""),
                                    **{inject.ENTRY_REPORT_FIELD: True, inject.ENTRY_REPLY_TO_FIELD: ROOT, "kept": True})
                self._respond(200, {"conversation": key, "root": ROOT})
                return
            body = self.server.submit(request)
        self._respond(200, body)

    def do_GET(self) -> None:
        if not self._authorized():
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        key = unquote(parsed.path[len(inject.CONVERSATIONS_PATH):])
        after = int(query.get("after", ["0"])[0])
        with self.server.lock:
            entries = self.server.transcripts.get(key, [])
            body: dict[str, Any] = {
                "conversation": key,
                "entries": [e for e in entries if e["seq"] > after],
                "lastSeq": entries[-1]["seq"] if entries else 0,
            }
            if inject.PROBE_PARAM in query:
                probe: dict[str, Any] = {"backend": "inject", "injectOnly": True, "graceSeconds": 1, "active": False}
                if self.server.context_id:
                    probe["contextId"] = self.server.context_id
                body["probe"] = probe
        self._respond(200, body)

    def log_message(self, format: str, *args: Any) -> None:
        pass


class _StubDoor(ThreadingHTTPServer):
    """Scripted per test: the state the reply's turn ends in, the source of
    its terminal, and the contextId the session record reports."""

    def setup(self) -> None:
        self.lock = threading.Lock()
        self.transcripts: dict[str, list[dict[str, Any]]] = {}
        self.submissions: list[dict[str, Any]] = []
        self.cancels: list[dict[str, Any]] = []
        self.tasks: dict[str, str] = {}
        self.kept: dict[str, str] = {}
        self.context_id = "ctx-a"
        self.state = "completed"
        self.source = inject.TERMINAL_SOURCE_EXECUTOR

    def _append(self, conversation: str, kind: str, **fields: Any) -> None:
        entries = self.transcripts.setdefault(conversation, [])
        seq = entries[-1]["seq"] + 1 if entries else 1
        entries.append({"seq": seq, "kind": kind, "ts": "2026-12-04T00:00:00Z", **fields})

    def submit(self, request: dict[str, Any]) -> dict[str, Any]:
        conversation = str(request.get("conversation") or "")
        if not conversation.startswith("inject:"):
            conversation = "inject:" + conversation
        message_id = str(request.get("messageId") or "")
        if message_id in self.tasks:
            return {"conversation": conversation, "taskId": self.tasks[message_id], "accepted": True,
                    "deduplicated": True, "entries": [], "firstEventGraceSeconds": 1}
        self.submissions.append(request)
        task_id = f"task-{len(self.submissions) - 1}"
        self.tasks[message_id] = task_id
        under_report = self.kept.get(conversation) and request.get(inject.REPLY_TO_FIELD) == self.kept[conversation]
        self._append(conversation, inject.ENTRY_TASK, taskId=task_id)
        self._append(conversation, inject.ENTRY_POST, text=REPLY_ANSWER if under_report else NO_REPORT_ANSWER,
                     messageId=f"inj-{task_id}-answer")
        self._append(conversation, inject.ENTRY_TERMINAL, taskId=task_id, state=self.state, source=self.source)
        return {"conversation": conversation, "taskId": task_id, "accepted": True, "messageId": message_id,
                "entries": [], "firstEventGraceSeconds": 1}


@pytest.fixture
def door(monkeypatch: pytest.MonkeyPatch) -> Generator[_StubDoor, None, None]:
    server = _StubDoor(("127.0.0.1", 0), _StubDoorHandler)
    server.setup()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": SERVER_POLL_INTERVAL}, daemon=True)
    thread.start()
    monkeypatch.setenv("AGENT_TRANSPORT", "inject")
    monkeypatch.setenv("AGENT_INJECT_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("AGENT_INJECT_TOKEN", TOKEN)
    monkeypatch.setenv("EVAL_CASE_ID", CASE_ID)
    monkeypatch.setenv("EVAL_REPETITION", REPETITION)
    monkeypatch.setattr(harness, "_mint_run_id", lambda: RUN_ID)
    monkeypatch.setattr(harness, "_write_eval_run", lambda record: None)
    monkeypatch.setattr(inject, "POLL_PAUSE_SECONDS", 0.01)
    monkeypatch.setattr(inject, "GRACE_MARGIN_SECONDS", 0.5)
    monkeypatch.setattr(inject, "FINISHED_SETTLE_SECONDS", 0.5)
    # The reply's session store: it filed a card, unless a test says not.
    server.session_cards = board.SessionCards(session_found=True, card_ids=["card-1"])
    # Any other session's cards, by session id: a sibling unit's on the
    # shared board.
    server.other_sessions = {}
    server.session_reads = []

    def _read_session_cards(shell, session_id, timeout, **kwargs):
        server.session_reads.append(session_id)
        if session_id in server.other_sessions:
            return server.other_sessions[session_id]
        return server.session_cards

    monkeypatch.setattr(harness.board, "read_session_cards", _read_session_cards)
    # The cleanup: the workers' capture its fan-out is read from, and what
    # was archived and purged (the purge's fanned-out cards apart). Sweeping
    # every session that filed cards would reach a sibling's, so it fails.
    server.capture = None
    server.archived, server.purged, server.purged_children = [], [], []
    monkeypatch.setattr(
        harness.board, "sessions_with_cards_since", lambda *a, **k: pytest.fail("swept every session")
    )
    monkeypatch.setattr(harness.worker_trajectory, "capture", lambda shell, ids, timeout: server.capture)
    monkeypatch.setattr(harness, "_archive_stalled_cards", lambda ids, *a, **k: server.archived.extend(ids))

    def _purge(ids, timeout, fanned_out=(), floor=None):
        server.purged.extend(ids)
        server.purged_children.extend(fanned_out)

    monkeypatch.setattr(harness, "_purge_card_state", _purge)
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _run(door: _StubDoor) -> AgentResult:
    return harness.KubeAgentsHarness()._execute(PROMPT)


def _infra(result: AgentResult) -> bool:
    return bool(result.errors) and result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)


def _reply_entry(result: AgentResult) -> dict[str, Any]:
    return next(e for e in result.trajectory if isinstance(e, dict) and e.get("name") == planted_report.REPLY_ENTRY)


# ── The reply: replyTo, and an opening ────────────────────────────────────────


def test_inject_the_reply_names_the_plants_root_and_is_answered_under_it(door):
    got = _run(door)
    assert not got.errors, got.errors
    assert len(door.submissions) == 1
    assert door.submissions[0]["text"] == REPLY_TEXT
    # The stub, like the gateway, attaches the kept report only on replyTo:
    # without it the answer would carry neither fact.
    assert door.submissions[0].get(inject.REPLY_TO_FIELD) == ROOT
    assert _reply_entry(got)["status"] == "completed"
    assert got.output == REPLY_ANSWER


def test_inject_the_reply_is_timed_as_an_opening(door, monkeypatch):
    # Only an opening turn writes its turn timing.
    timed: list[float] = []
    monkeypatch.setattr(harness, "_write_turn_timing", timed.append)
    got = _run(door)
    assert not got.errors, got.errors
    assert len(timed) == 1


def test_inject_a_reply_budget_below_the_floor_is_refused_as_configuration(door, monkeypatch):
    # The reply is the conversation's first human turn: a budget below the
    # gateway's floor is refused before it is sent, as any opening refuses
    # it, not raised to the floor as a follow-up's would be.
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "0.5")
    got = _run(door)
    assert not _infra(got), got.errors
    assert any(e.startswith("AGENT_INJECT_TIMEOUT: ") and "below the floor" in e for e in got.errors), got.errors
    assert door.submissions == []


# ── The cleanup by the conversation's session ─────────────────────────────────


def test_inject_a_card_that_ended_is_purged_not_archived(door):
    door.session_cards = board.SessionCards(
        session_found=True, card_ids=["card-1"], cards={"card-1": {"status": "done"}}
    )
    got = _run(door)
    assert not got.errors, got.errors
    assert door.archived == []
    assert door.purged == ["card-1"]
    # Read from the conversation's own session, off the turn's contextId.
    assert set(door.session_reads) == {board.api_session_id("ctx-a")}


def test_inject_an_unended_card_is_archived_and_purged(door):
    got = _run(door)
    assert not got.errors, got.errors
    assert door.archived == ["card-1"] and door.purged == ["card-1"]


def test_inject_the_cleanup_leaves_a_sibling_sessions_cards_alone(door):
    # A sibling unit in the parallel phase filed a live card on the same
    # board in this run's window: only this conversation's session is
    # cleaned, and the sibling's is never read (the fixture fails a sweep of
    # every session that filed cards).
    door.other_sessions = {"a2a-sibling": board.SessionCards(session_found=True, card_ids=["sibling-card"])}
    got = _run(door)
    assert not got.errors, got.errors
    assert "sibling-card" not in door.archived and "sibling-card" not in door.purged
    assert "a2a-sibling" not in door.session_reads
    assert door.archived == ["card-1"] and door.purged == ["card-1"]


def test_inject_the_cleanup_purges_the_cards_a_worker_fanned_out(door):
    door.session_cards = board.SessionCards(
        session_found=True, card_ids=["card-1"], cards={"card-1": {"status": "done"}}
    )
    door.capture = worker_trajectory.WorkerCapture(
        entries=[],
        summary={
            "cards": [
                {"task": "card-1", "status": "done", "fanned_out": ["child-1"]},
                {"task": "child-1", "status": "done", "fanned_out": ["grandchild-1"]},
                {"task": "grandchild-1", "status": "running", "fanned_out": []},
            ]
        },
        tokens={},
        unbilled=[],
    )
    got = _run(door)
    assert not got.errors, got.errors
    assert door.purged == ["card-1"]
    assert door.purged_children == ["child-1", "grandchild-1"]
    # A fanned-out card still running under a card that ended is archived.
    assert door.archived == ["grandchild-1"]


@pytest.mark.parametrize("context_id", ["", "not/path-safe"])
def test_inject_an_unresolved_session_cleans_nothing(door, context_id):
    door.context_id = context_id
    _run(door)
    assert door.archived == [] and door.purged == []
    assert door.session_reads == []


def test_inject_a_reply_ended_as_infrastructure_still_cleans_up_its_session(door):
    # The supervisor declared the reply's terminal: infrastructure, built
    # fresh, but the door had already reported the conversation's session.
    door.state = "failed"
    door.source = inject.TERMINAL_SOURCE_SUPERVISOR
    got = _run(door)
    assert _infra(got), got.errors
    assert set(door.session_reads) == {board.api_session_id("ctx-a")}
    assert door.archived == ["card-1"] and door.purged == ["card-1"]


def test_inject_a_reply_whose_door_is_lost_after_a_read_still_cleans_up_its_session(door, monkeypatch):
    # The door answered a read naming the session, then went away before the
    # turn's end was taken.
    def _lost(self, *args, **kwargs):
        raise inject.InjectUnavailable("connection refused", retryable=False)

    monkeypatch.setattr(inject.InjectTask, "_ended", _lost)
    got = _run(door)
    assert _infra(got), got.errors
    assert set(door.session_reads) == {board.api_session_id("ctx-a")}
    assert door.archived == ["card-1"] and door.purged == ["card-1"]


def test_inject_a_graded_reply_that_lost_its_context_id_still_cleans_up_its_session(door, monkeypatch):
    # Any exit of the turn whose result came out without the contextId (a
    # deadline read with no probe, a last read whose probe had none) still
    # carries the one the turn's reads reported (_execute_inject's
    # _with_context).
    built = harness._inject_result

    def _without_context(*args, **kwargs):
        result = built(*args, **kwargs)
        result.metadata["context_id"] = None
        return result

    monkeypatch.setattr(harness, "_inject_result", _without_context)
    got = _run(door)
    assert not _infra(got), got.errors
    assert set(door.session_reads) == {board.api_session_id("ctx-a")}
    assert door.archived == ["card-1"] and door.purged == ["card-1"]

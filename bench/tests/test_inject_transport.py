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

"""Functional tests for the inject transport.

A local HTTP stub stands in for the A2A gateway's inject side door, serving
the three endpoints the real one serves (submit, the read route with its
probe, cancel) and scripted with the transcript a given task produced and
what the gateway's record shows. ``AGENT_INJECT_URL`` points the harness at
it, so nothing here spawns ``kubectl``. This exercises the full preflight ->
submit -> poll -> fold -> classify -> AgentResult path the eval harness
consumes.

The stub's replies are shaped from what the gateway actually posts
(``a2a/gateway/relay.go``): a placeholder that gets edited as the rolling
progress line, the deliverable as its own post, and a terminal entry after
both. Its probe is shaped from ``probeReport`` in ``a2a/gateway/inject.go``:
a pure read of the record, which the harness classifies. It also demands the
bearer token on every request, as the door does, and dedupes a POST on its
message id, as the door does.
"""

from __future__ import annotations

import http.server
import itertools
import json
import logging
import re
import socket
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from kube_agents_bench import a2a_door, board, harness, model_time, transcript, worker_trajectory
from kube_agents_bench import inject_transport as inject
from kube_agents_bench import profile_hook, pushed_report, scoring, stop_hook
from kube_agents_bench.harness import KubeAgentsHarness


@pytest.fixture(autouse=True)
def _no_session_opening_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests grade the door's fold, not the session pod's capture of
    the opening turn, which ``test_session_trajectory.py`` covers: the
    entry would exec into a session pod, or add an ``error`` entry for a
    stub door that reports no route, to every record here."""
    monkeypatch.setattr(harness, "_session_opening_entry", lambda exchange, session_capture: None)

# The gateway's own placeholder, which the relay then edits in place. Spelled
# here because the stub has to behave like the gateway, not because the
# transport recognises it -- the whole point of the deliverable rule is that
# the harness never matches on this string.
PLACEHOLDER = "⏳ submitted…"
# What the harness logs per transport failure, and how the stub's scripted
# standby 503 reads in it.
_TRANSPORT_FAILURE = "failed in transport"
_SCRIPTED_503 = "HTTP 503"
PLACEHOLDER_ID = "inj-1"
RESULT_ID = "inj-2"

# The bearer token the stub requires, and what the harness is told to present.
TOKEN = "stub-inject-token"
# The gateway's first-event grace, as the stub reports it. Small, so a test
# that exercises the deadline sits above the floor with a one-second budget
# once the fixture shrinks the margin.
GRACE_SECONDS = 1
# The run, case and repetition the fixture pins, so the key and message id
# are predictable: ``run-test/case-under-test/2``.
RUN_ID = "run-test"
CASE_ID = "case-under-test"
REPETITION = "2"
CONVERSATION = f"{RUN_ID}/{CASE_ID}/{REPETITION}"
# The harness's real run-id mint, which the fixture replaces with a fixed one
# so the key and message id are predictable; the tests about minting put it
# back.
REAL_MINT_RUN_ID = harness._mint_run_id


def entry(seq: int, kind: str, **fields: Any) -> dict[str, Any]:
    """One transcript entry in the gateway's shape."""
    return {"seq": seq, "kind": kind, "ts": "2026-09-17T00:00:00Z", **fields}


def completed_transcript(task_id: str, answer: str) -> list[dict[str, Any]]:
    """The entries a task that ran and answered leaves behind."""
    return [
        entry(1, inject.ENTRY_TASK, taskId=task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_EDIT, text="⚙️ **working** — reading the fleet", messageId=PLACEHOLDER_ID),
        entry(4, inject.ENTRY_POST, text=answer, messageId=RESULT_ID),
        entry(5, inject.ENTRY_EDIT, text="✅ **completed**", messageId=PLACEHOLDER_ID),
        entry(6, inject.ENTRY_TERMINAL, taskId=task_id, state="completed",
              source=inject.TERMINAL_SOURCE_EXECUTOR),
    ]


def running_transcript(task_id: str, *posts: str) -> list[dict[str, Any]]:
    """The entries of a task an executor took and has not finished."""
    entries = [
        entry(1, inject.ENTRY_TASK, taskId=task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_EDIT, text="⚙️ **working**", messageId=PLACEHOLDER_ID),
    ]
    for i, text in enumerate(posts):
        entries.append(entry(4 + i, inject.ENTRY_POST, text=text, messageId=f"inj-{10 + i}"))
    return entries


class _StubGatewayHandler(BaseHTTPRequestHandler):
    """The inject door's three endpoints, scripted per test."""

    server: _StubGatewayServer

    def _respond(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _authorized(self) -> bool:
        """The door refuses every unauthenticated request, so the stub does."""
        presented = self.headers.get(inject.AUTHORIZATION_HEADER, "")
        self.server.seen_authorization.append(presented)
        if presented == inject.BEARER_PREFIX + self.server.token:
            return True
        self._respond(401, {"error": "the inject door requires a bearer token"})
        return False

    def do_POST(self) -> None:
        if not self._authorized():
            return
        length = int(self.headers.get("Content-Length", 0))
        request = json.loads(self.rfile.read(length)) if length else {}
        parsed = urlparse(self.path)
        if parsed.path.endswith(inject.CANCEL_SUFFIX):
            self.server.cancels.append(request)
            self.server.calls.append("cancel")
            self.server.entries = self.server.entries + self.server.on_cancel
            self._respond(
                200,
                {
                    "conversation": "inject:" + CONVERSATION,
                    "entries": [],
                    "cancelPublished": self.server.cancel_published,
                    "refusal": "" if self.server.cancel_published else inject.REFUSAL_NO_CANCEL,
                    "firstEventGraceSeconds": self.server.grace_seconds,
                },
            )
            return
        self.server.submissions.append(request)
        self.server.calls.append("submit")
        attempts = len(self.server.submissions)
        if self.server.submit_status is not None and (
            self.server.submit_failures < 0 or attempts <= self.server.submit_failures
        ):
            self._respond(self.server.submit_status, {"error": "no"})
            return
        conversation = "inject:" + str(request.get("conversation") or "")
        if not self.server.accept_submissions:
            self._respond(
                200,
                {
                    "conversation": conversation,
                    "accepted": False,
                    "note": self.server.refusal_note,
                    "refusal": self.server.refusal_code,
                    "entries": [],
                    "firstEventGraceSeconds": self.server.grace_seconds,
                },
            )
            return
        # The door dedupes on the message id: a repeat is answered with the
        # task the first one started, and nothing is routed for it.
        message_id = str(request.get("messageId") or "")
        deduplicated = bool(message_id) and message_id in self.server.accepted_ids
        if message_id:
            self.server.accepted_ids.append(message_id)
        body: dict[str, Any] = {
            "conversation": conversation,
            "taskId": self.server.task_id,
            "accepted": True,
            "messageId": message_id or "inj-msg-1",
            "entries": [],
            "firstEventGraceSeconds": self.server.grace_seconds,
        }
        if deduplicated:
            body["deduplicated"] = True
        if self.server.accepted_at is None:
            self.server.accepted_at = time.monotonic()
        if attempts <= self.server.dropped_replies:
            # Accepted and started, and the reply lost: the socket closes
            # before a status line, as a dying port-forward's does.
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        self._respond(200, body)

    def do_GET(self) -> None:
        if not self._authorized():
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        after = int(query.get("after", ["0"])[0])
        probed = query.get(inject.PROBE_PARAM, ["0"])[0] != "0"
        task = query.get("task", [""])[0]
        failed = self.server.poll_fails()
        self.server.polls.append(
            {
                "path": parsed.path,
                "after": after,
                "task": task,
                "probe": probed,
                "wait": int(query.get("wait", ["0"])[0]),
                "failed": failed,
            }
        )
        if failed:
            if self.server.poll_retry_after is not None:
                # As a gateway standby answers: a 503 naming how long to wait.
                self.send_response(self.server.poll_status or 503)
                self.send_header("Retry-After", self.server.poll_retry_after)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_error(self.server.poll_status or 503)
            return
        probe: dict[str, Any] | None = None
        if probed:
            self.server.calls.append("probe" if self.server.submissions else "preflight")
            chain = query.get(inject.USAGE_PARAM, [""])[0] == inject.USAGE_CHAIN
            probe = self.server.probe_report(task, chain)
        fresh = [e for e in self.server.entries if e["seq"] > after]
        # The gateway serves at most what it has; a page cap is what makes the
        # `after` contract worth testing at all.
        page = fresh[: self.server.page_size] if self.server.page_size else fresh
        last_seq = page[-1]["seq"] if page else (self.server.entries[-1]["seq"] if self.server.entries else 0)
        body: dict[str, Any] = {
            "conversation": "inject:" + CONVERSATION,
            "entries": page,
            "lastSeq": last_seq,
        }
        if self.server.terminal_out_of_band and not fresh:
            body["terminal"] = self.server.terminal_out_of_band
        if probe is not None:
            body["probe"] = probe
        self._respond(200, body)

    def log_message(self, format: str, *args: Any) -> None:
        pass  # keep pytest output clean


class _StubGatewayServer(ThreadingHTTPServer):
    task_id: str = "task-abc123"
    entries: list[dict[str, Any]]
    submissions: list[dict[str, Any]]
    polls: list[dict[str, Any]]
    cancels: list[dict[str, Any]]
    seen_authorization: list[str]
    # Message ids the stub has accepted a POST for, which is what it dedupes on.
    accepted_ids: list[str]
    # The order the calls arrived in ("preflight", "submit", "probe",
    # "cancel"): the contracts under test are that the read precedes the
    # POST and that a cancel never precedes a read.
    calls: list[str]
    token: str = TOKEN
    # Entries the stub appends when the cancel route is called -- the gateway
    # acknowledges a cancel on the conversation, and the executor may confirm.
    on_cancel: list[dict[str, Any]]
    # What successive probed reads report as the executor's state; the last
    # repeats once the list is exhausted. Empty means "working" for as long
    # as the task is active -- what the real gateway answers for a task an
    # executor took. "" is a stream with no event.
    executor_states: list[str]
    # Entries the stub appends at the start of the first probed read after
    # finish_after_active_reads reads of the active task, so a test can
    # finish the task after the harness has seen given states, whatever the
    # runner's speed. 0 leaves the entries alone.
    on_finish: list[dict[str, Any]]
    finish_after_active_reads: int = 0
    probed_reads: int = 0
    active_reads: int = 0
    # Overrides on the probe. probe_active None derives it: active until the
    # transcript carries this task's terminal, and never before a POST.
    probe_active: bool | None = None
    probe_final: bool = False
    # Whether the probe says the stream reached working behind whatever
    # state it shows now (the gateway's reachedWorking).
    probe_reached_working: bool = False
    probe_detached: bool = False
    probe_age_seconds: int = 0
    # The fold's terminal on the read, when probe_final: whose word it is,
    # the result artifact's text, the terminal's message.
    probe_terminal_source: str = ""
    probe_result: str = ""
    probe_reason: str = ""
    probe_error: str = ""
    inject_only: bool = True
    backend: str = "inject"
    # The first-event grace the stub reports.
    grace_seconds: int = GRACE_SECONDS
    accept_submissions: bool = True
    # Whether the door reports that a cancel reached the bus. False is the
    # gateway refusing it or failing to publish it, which is a 200 too.
    cancel_published: bool = True
    refusal_note: str = "the gateway answered without starting a task"
    # The machine-readable half of a refusal, which is what the harness
    # branches on; "" is a door too old to send one.
    refusal_code: str = ""
    # Non-None makes a POST answer with that status instead; submit_failures
    # bounds how many leading POSTs do (-1: all of them).
    submit_status: int | None = None
    submit_failures: int = -1
    # How many leading POSTs the stub accepts -- recorded, the task started
    # -- and then drops the connection on before the status line, which is
    # a tunnel dying between the door's accept and its reply.
    dropped_replies: int = 0
    # Non-None makes GETs answer with that status: every GET when
    # poll_failures is -1, otherwise the first poll_failures GETs that
    # arrive poll_fail_after_seconds or more after the first accepted POST,
    # which is a tunnel dropping mid-task.
    poll_status: int | None = None
    # A Retry-After the failed GETs carry; None sends none.
    poll_retry_after: str | None = None
    poll_failures: int = -1
    poll_fail_after_seconds: float = 0.0
    failed_polls: int = 0
    accepted_at: float | None = None
    # Serve at most this many entries per GET; 0 means all of them.
    page_size: int = 0
    # A terminal the gateway reports out of band once the entries are drained,
    # which is how a late reader learns an answer it missed.
    terminal_out_of_band: str = ""
    # The task's tool-call trace, as a door that shows it carries it on
    # every probed read that names the task (``activity``, present as ``[]``
    # for a run that called nothing); None is a door older than the field,
    # which sends no key. ``probe_activity_dropped`` is the door's count of
    # the oldest entries its cap cut; ``probe_progress`` the heartbeat line.
    probe_activity: list[dict[str, Any]] | None = None
    probe_activity_dropped: int = 0
    probe_progress: str = ""
    # The conversation's contextId, which the door reports from the session
    # record on every probed read; "" is a door older than the field.
    probe_context_id: str = ""
    # The conversation's live confirm offer (inject.PROBE_OFFER_ID_KEY), on
    # every probed read after a POST; "" leaves the key out, as a door with no
    # live offer, or one older than the field, does.
    probe_offer_id: str = ""
    # The front door's usage as a door that reports it carries it on a read
    # that names the task and asks (``usage=chain``); None is a door older
    # than the field, or a turn that published none, and sends no key.
    probe_usage: dict[str, Any] | None = None
    # The chain's child tasks' usage and the partial flag, sent beside it.
    probe_child_usage: dict[str, Any] | None = None
    # The read route's childAddressees on the chain read after the terminal;
    # None leaves the key out, as a door older than the field does.
    probe_child_addressees: list[str] | None = None
    # The read route's childCount on the same read; None leaves the key out.
    probe_child_count: int | None = None
    # The session pod that ran the task (inject.PROBE_SESSION_POD_KEY), on a
    # read that names it: "" for none. None leaves the key out, as a door
    # older than the field does.
    probe_session_pod: str | None = None
    probe_usage_partial: bool = False
    # The read route's front door (inject.PROBE_ROUTE_KEY) on a read that
    # names the task; "" leaves the key out, as a door older than it does.
    probe_route: str = ""
    # The read route's children (inject.PROBE_CHILDREN_KEY) on the chain read
    # after the terminal; None leaves the key out, as a door older than the
    # field does, and every other read does.
    probe_children: list[dict[str, Any]] | None = None

    def poll_fails(self) -> bool:
        """Whether this GET is one of the scripted failures."""
        if self.poll_status is None:
            return False
        if self.poll_failures < 0:
            return True
        if self.accepted_at is None or self.failed_polls >= self.poll_failures:
            return False
        if time.monotonic() - self.accepted_at < self.poll_fail_after_seconds:
            return False
        self.failed_polls += 1
        return True

    def probe_report(self, task: str = "", chain: bool = False) -> dict[str, Any]:
        self.probed_reads += 1
        if (
            self.finish_after_active_reads
            and self.active_reads >= self.finish_after_active_reads
            and self.on_finish
        ):
            self.entries = self.entries + self.on_finish
            self.on_finish = []
        finished = any(
            e["kind"] == inject.ENTRY_TERMINAL and e.get("taskId") == self.task_id
            for e in self.entries
        )
        active = self.probe_active
        if active is None:
            active = bool(self.submissions) and not finished
        report: dict[str, Any] = {
            "backend": self.backend,
            "injectOnly": self.inject_only,
            "graceSeconds": self.grace_seconds,
            "active": active,
        }
        if self.probe_context_id and self.submissions:
            report["contextId"] = self.probe_context_id
        if self.probe_offer_id and self.submissions:
            report[inject.PROBE_OFFER_ID_KEY] = self.probe_offer_id
        if self.probe_activity is not None and task == self.task_id:
            # A door that shows the trace: with ``task=`` the read describes
            # the named task whether or not the record still holds it as
            # active, and carries its trace whole on every read.
            report["taskId"] = self.task_id
            report["activity"] = list(self.probe_activity)
            if self.probe_activity_dropped:
                report["activityDropped"] = self.probe_activity_dropped
            if self.probe_progress:
                report["progress"] = self.probe_progress
        if self.probe_child_addressees is not None and chain and task == self.task_id:
            report["taskId"] = self.task_id
            report["childAddressees"] = list(self.probe_child_addressees)
        if self.probe_child_count is not None and chain and task == self.task_id:
            report["taskId"] = self.task_id
            report["childCount"] = self.probe_child_count
        if self.probe_session_pod is not None and task == self.task_id:
            report["taskId"] = self.task_id
            report[inject.PROBE_SESSION_POD_KEY] = self.probe_session_pod
        if self.probe_route and task == self.task_id:
            report["taskId"] = self.task_id
            report[inject.PROBE_ROUTE_KEY] = self.probe_route
        if self.probe_children is not None and chain and task == self.task_id:
            report["taskId"] = self.task_id
            report[inject.PROBE_CHILDREN_KEY] = [dict(c) for c in self.probe_children]
        if self.probe_usage is not None and chain and task == self.task_id:
            report["taskId"] = self.task_id
            report["usage"] = dict(self.probe_usage)
            if self.probe_child_usage is not None:
                report["childUsage"] = dict(self.probe_child_usage)
            if self.probe_usage_partial:
                report["usagePartial"] = True
        if active:
            # Scripted states advance per read of the ACTIVE task, so the
            # preflight read (before any POST) does not consume one.
            self.active_reads += 1
            if self.executor_states:
                idx = min(self.active_reads - 1, len(self.executor_states) - 1)
                state = self.executor_states[idx]
            else:
                state = inject.STATE_WORKING
            report.update(
                {
                    "taskId": self.task_id,
                    "submittedAt": "2026-09-17T00:00:00Z",
                    "ageSeconds": self.probe_age_seconds,
                    "detached": self.probe_detached,
                    "executorState": state,
                    "final": self.probe_final,
                }
            )
            if self.probe_reached_working:
                report["reachedWorking"] = True
            if self.probe_final:
                report["terminalSource"] = self.probe_terminal_source
                report["result"] = self.probe_result
                report["reason"] = self.probe_reason
            if self.entries:
                posts = [e for e in self.entries if e["kind"] == inject.ENTRY_POST]
                if posts:
                    report["lastPost"] = posts[-1]
        if self.probe_error:
            report["error"] = self.probe_error
        return report


@pytest.fixture
def stub_gateway(monkeypatch: pytest.MonkeyPatch) -> Generator[_StubGatewayServer, None, None]:
    server = _StubGatewayServer(("127.0.0.1", 0), _StubGatewayHandler)
    server.entries = []
    server.submissions = []
    server.polls = []
    server.cancels = []
    server.seen_authorization = []
    server.accepted_ids = []
    server.calls = []
    server.on_cancel = []
    server.executor_states = []
    server.on_finish = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("AGENT_TRANSPORT", "inject")
    monkeypatch.setenv("AGENT_INJECT_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("AGENT_INJECT_TOKEN", TOKEN)
    monkeypatch.setattr(harness, "_mint_run_id", lambda: RUN_ID)
    monkeypatch.setenv("EVAL_CASE_ID", CASE_ID)
    monkeypatch.setenv("EVAL_REPETITION", REPETITION)
    # The poll pause is dead time in a test whose stub answers instantly.
    monkeypatch.setattr(inject, "POLL_PAUSE_SECONDS", 0.01)
    # And so are the real-world margins. They are floors on how long the
    # harness waits before deciding a task is over, sized against a gateway
    # whose grace defaults to ten minutes; a test asserting what happens AT
    # the deadline should not have to sit through them.
    # test_the_budget_floor_is_the_grace_plus_a_real_margin pins the real
    # values, which is where that property belongs.
    monkeypatch.setattr(inject, "GRACE_MARGIN_SECONDS", 0.5)
    monkeypatch.setattr(inject, "CANCEL_SETTLE_SECONDS", 5.0)
    monkeypatch.setattr(inject, "FINISHED_SETTLE_SECONDS", 0.5)
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def infra(result: Any) -> bool:
    return bool(result.errors) and result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)


def status_entries(result: Any) -> list[tuple[str, bool]]:
    """The lifecycle the record carries, as (state, final) pairs in order."""
    return [
        (e["args"]["state"], e["args"]["final"])
        for e in result.trajectory
        if e["name"] == inject.EVENT_ENTRY_STATUS
    ]


# --------------------------------------------------------------------------
# The happy path: submit, fold, grade.


def test_the_deliverable_is_the_post_nothing_rewrote(stub_gateway: _StubGatewayServer) -> None:
    """The answer a customer reads is a post of its own; the rolling status
    line is a post the relay keeps editing. Telling them apart by "was this
    ever edited" is what keeps the harness out of the business of recognising
    the relay's prose."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "the fleet is fine")

    result = KubeAgentsHarness().run("how is the fleet?")

    assert result.output == "the fleet is fine"
    assert result.metadata["final_message"] == "the fleet is fine"
    assert result.metadata["terminal_state"] == "completed"
    assert result.metadata["task_id"] == stub_gateway.task_id
    assert not result.errors


def test_the_prompt_reaches_the_gateway_as_a_chat_message(
    stub_gateway: _StubGatewayServer,
) -> None:
    """The submission is a message from a mapped author on a conversation --
    the same three fields any other backend delivers -- keyed by run, case
    and repetition."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    KubeAgentsHarness().run("check the pods")

    submission = stub_gateway.submissions[0]
    assert submission["text"] == "check the pods"
    assert submission["author"] == inject.DEFAULT_AUTHOR
    assert submission["conversation"] == CONVERSATION
    assert submission["messageId"] == CONVERSATION


def test_the_transcript_stash_carries_the_answer(stub_gateway: _StubGatewayServer) -> None:
    """The text verifiers read the stash, not the AgentResult, so a transport
    whose result is right and whose stash is empty grades every case at
    zero."""
    from kube_agents_bench import transcript

    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "OOMKilled on payments-api")

    KubeAgentsHarness().run("why is it crashing?")

    snapshot = transcript.get()
    assert snapshot is not None
    assert "OOMKilled" in snapshot.output
    assert "OOMKilled" in snapshot.final_message


def test_a_paged_poll_reads_every_entry_once(stub_gateway: _StubGatewayServer) -> None:
    """The `after` contract: a reader that passes back the gateway's lastSeq
    sees every later entry exactly once. A gap loses the deliverable and a
    repeat double-counts it."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "paged answer")
    stub_gateway.page_size = 2

    result = KubeAgentsHarness().run("go")

    assert result.output == "paged answer"
    # Six entries at two per page is at least three polls, and the transport
    # must have advanced its cursor each time rather than re-reading page one.
    afters = [poll["after"] for poll in stub_gateway.polls if poll["task"]]
    assert afters == sorted(afters)
    assert len(set(afters)) > 1
    posts = [e for e in result.trajectory if e["name"] == inject.EVENT_ENTRY_POST]
    assert len(posts) == 2


# The opening turn's timing file: hack/ci-eval-pr.sh sets
# KUBE_AGENTS_TIMING_FILE per repetition, and under spec.mode next every rep
# goes through this door, so a door that writes none leaves the dashboard's
# turn-1 latency empty.


def test_the_opening_task_is_timed_to_its_terminal(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    target = tmp_path / "timing.json"
    monkeypatch.setenv("KUBE_AGENTS_TIMING_FILE", str(target))
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "timed answer")

    started = time.monotonic()
    result = KubeAgentsHarness().run("how long?")
    took = time.monotonic() - started

    assert not result.errors
    timing = json.loads(target.read_text(encoding="utf-8"))
    assert set(timing) == {"turn1_s"}
    assert 0 <= timing["turn1_s"] <= took
    # And the stretch from asking the pod for its clock to that terminal is
    # on the result, for the model-time read's ceiling: no shorter than the
    # turn, which began after the clock was asked for.
    assert timing["turn1_s"] <= result.metadata[harness._META_OPENING_AFTER_FLOOR] <= took


def test_the_replys_shape_counts_the_tasks_posts(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The status placeholder the relay edited is still a message in the
    thread; the answer is the post that carries it."""
    target = tmp_path / "shape.json"
    monkeypatch.setenv("KUBE_AGENTS_SHAPE_FILE", str(target))
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "**Two pods are OOMKilled.**")

    result = KubeAgentsHarness().run("anything failing?")

    assert not result.errors
    shape = json.loads(target.read_text(encoding="utf-8"))
    assert shape["bot_messages"] == 2
    assert shape["opens_on_verdict"] is True
    assert shape["answer_words"] == 4


def test_an_opening_task_at_its_budget_writes_no_timing(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The budget is not how long the turn took, as the api path's timed-out
    turn writes nothing."""
    target = tmp_path / "timing.json"
    monkeypatch.setenv("KUBE_AGENTS_TIMING_FILE", str(target))
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert any("did not reach a terminal state" in e for e in result.errors)
    assert not target.exists()


@pytest.mark.parametrize(
    ("source", "reason", "is_infra"),
    [
        (inject.TERMINAL_SOURCE_EXECUTOR, "reason: hermes-exited-nonzero - exit status 1", False),
        (inject.TERMINAL_SOURCE_GATEWAY, "", True),
    ],
)
def test_an_opening_task_that_did_not_complete_writes_no_timing(
    stub_gateway: _StubGatewayServer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    source: str,
    reason: str,
    is_infra: bool,
) -> None:
    """Only a completed opening task is timed, as only a turn that answered
    is on the api path: a graded failure and a terminal the gateway declared
    (infrastructure) both write nothing."""
    target = tmp_path / "timing.json"
    monkeypatch.setenv("KUBE_AGENTS_TIMING_FILE", str(target))
    stub_gateway.entries = [
        entry(1, inject.ENTRY_TASK, taskId=stub_gateway.task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_POST, text="❌ failed", messageId=RESULT_ID),
        entry(4, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="failed",
              source=source, reason=reason),
    ]

    result = KubeAgentsHarness().run("break")

    assert infra(result) is is_infra
    assert not target.exists()


def test_an_opening_post_whose_reply_was_lost_writes_no_timing(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The door may have started the task on the POST whose reply never came,
    and its dedupe hands the retry that same task, so when the turn began is
    unknown: no time is written rather than one counted from the retry."""
    target = tmp_path / "timing.json"
    monkeypatch.setenv("KUBE_AGENTS_TIMING_FILE", str(target))
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")
    original = inject.InjectTask.submit
    calls: list[int] = []

    def _lost_once(task: inject.InjectTask) -> str:
        calls.append(1)
        if len(calls) == 1:
            task.unanswered_post = True
            raise inject.InjectUnavailable("reply lost", answered=False)
        return original(task)

    monkeypatch.setattr(inject.InjectTask, "submit", _lost_once)

    result = KubeAgentsHarness().run("hello")

    assert result.output == "done"
    assert len(calls) == 2
    assert not target.exists()


def test_a_refused_opening_task_writes_no_timing(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    target = tmp_path / "timing.json"
    monkeypatch.setenv("KUBE_AGENTS_TIMING_FILE", str(target))
    stub_gateway.accept_submissions = False
    stub_gateway.refusal_code = inject.REFUSAL_UNVERIFIED_AUTHOR
    stub_gateway.refusal_note = "an author the principal map does not know"

    result = KubeAgentsHarness().run("who am I?")

    assert infra(result)
    assert not target.exists()


def test_a_terminal_reported_out_of_band_is_still_seen(stub_gateway: _StubGatewayServer) -> None:
    """A reader that arrives after the event must learn the answer rather than
    waiting out its deadline for one that has been and gone."""
    stub_gateway.entries = [
        entry(1, inject.ENTRY_TASK, taskId=stub_gateway.task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_POST, text="answered before you looked", messageId=RESULT_ID),
        # The relay edits the rolling line at the terminal, always; a stub
        # that skips it leaves its own placeholder looking like an answer.
        entry(4, inject.ENTRY_EDIT, text="✅ **completed**", messageId=PLACEHOLDER_ID),
    ]
    stub_gateway.terminal_out_of_band = "completed"

    result = KubeAgentsHarness().run("late")

    assert result.metadata["terminal_state"] == "completed"
    assert result.output == "answered before you looked"


def test_a_transcript_rebuilt_by_the_next_gateway_is_read_on_from_the_old_cursor(
    stub_gateway: _StubGatewayServer,
) -> None:
    """A gateway handover mid-task: the next gateway rebuilds the
    conversation from its session record and numbers it from its serving
    start in milliseconds (#7456). The cursor the harness carried from the
    first gateway sits far below that, so it reads on to the answer with no
    change on this side."""
    base = 1_795_000_000_000
    stub_gateway.entries = running_transcript(stub_gateway.task_id)
    stub_gateway.on_finish = [
        entry(base, inject.ENTRY_TASK, taskId=stub_gateway.task_id, recovered=True),
        # The next gateway mints message ids from its serving base too, so
        # none collides with a post the first gateway made and edited.
        entry(base + 1, inject.ENTRY_POST, text="read on after the handover", messageId=f"inj-{base + 1}", recovered=True),
        entry(base + 2, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="completed",
              source=inject.TERMINAL_SOURCE_EXECUTOR, recovered=True),
    ]
    stub_gateway.finish_after_active_reads = 1

    result = KubeAgentsHarness().run("across a handover")

    assert result.metadata["terminal_state"] == "completed"
    assert result.output == "read on after the handover"
    assert not result.errors


def test_a_door_whose_numbering_restarted_below_the_cursor_is_read_from_the_start(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rollback mid-task: the harness holds a cursor from a gateway that
    numbered from its serving start, and the older gateway it now reaches
    numbers from 1. Its lastSeq answers below the cursor, and the harness
    reads from the start instead of filtering every new entry out."""
    base = 1_795_000_000_000
    stub_gateway.entries = [
        entry(base, inject.ENTRY_TASK, taskId=stub_gateway.task_id),
        entry(base + 1, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
    ]
    stub_gateway.on_finish = []
    stub_gateway.finish_after_active_reads = 1
    rolled_back = [
        entry(1, inject.ENTRY_POST, text="read from the start", messageId="inj-7"),
        entry(2, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="completed",
              source=inject.TERMINAL_SOURCE_EXECUTOR),
    ]
    original = stub_gateway.probe_report

    def roll_back(task: str = "", chain: bool = False) -> dict[str, Any]:
        if stub_gateway.active_reads >= 1 and stub_gateway.entries[0]["seq"] == base:
            stub_gateway.entries = rolled_back
        return original(task, chain)

    stub_gateway.probe_report = roll_back  # type: ignore[method-assign]
    # A short budget, so a harness that filters the new entries out fails
    # at its deadline rather than hanging the suite.
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "4")

    result = KubeAgentsHarness().run("across a rollback")

    assert result.metadata["terminal_state"] == "completed"
    assert "read from the start" in result.output
    assert not result.errors


def test_the_record_carries_the_lifecycle_as_status_events(
    stub_gateway: _StubGatewayServer,
) -> None:
    """Every executor state the read route showed, and the terminal, land in
    the trajectory as a2a.status-update entries -- the same name the bus
    transport uses, and the final one is what rung 3 accepts in place of a
    token count. Tokens stay null (the stub reports no usage); latency is the harness's."""
    stub_gateway.executor_states = ["submitted", "working"]
    stub_gateway.entries = running_transcript(stub_gateway.task_id)
    # Two reads see the task running before the terminal appears. Counted in
    # reads, not seconds: a timer lost the race on a slow runner (#6212).
    stub_gateway.finish_after_active_reads = len(stub_gateway.executor_states)
    stub_gateway.on_finish = [
        entry(4, inject.ENTRY_POST, text="all quiet", messageId=RESULT_ID),
        entry(5, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="completed",
              source=inject.TERMINAL_SOURCE_EXECUTOR),
    ]
    result = KubeAgentsHarness().run("watch it")

    assert result.output == "all quiet"
    assert status_entries(result) == [("submitted", False), ("working", False), ("completed", True)]
    assert result.metadata["executor_states"] == ["submitted", "working", "completed"]
    assert all(v is None for v in result.tokens.values())
    # The lifecycle is recorded once per state, however many reads saw it.
    assert stub_gateway.probed_reads >= 3


def test_the_record_stores_the_run_case_and_repetition(
    stub_gateway: _StubGatewayServer,
) -> None:
    """The gateway's ingress log joins the backend message id to the
    correlationId; the record stores the same triple, so the join reaches the
    eval record with nothing else added."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    result = KubeAgentsHarness().run("go")

    assert result.metadata["run_id"] == RUN_ID
    assert result.metadata["case_id"] == CASE_ID
    assert result.metadata["repetition"] == REPETITION
    assert result.metadata["message_id"] == CONVERSATION
    assert result.metadata["conversation"] == "inject:" + CONVERSATION
    assert result.metadata["inject_only"] is True
    assert result.metadata["backend"] == "inject"


def test_the_run_id_is_minted_outside_the_presubmit(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither variable is set on a developer's machine: the run id is minted
    per invocation, so two concurrent runs never share a key, and the case
    and repetition fall back to fixed names so the key stays well-formed."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")
    monkeypatch.setattr(harness, "_mint_run_id", REAL_MINT_RUN_ID)
    monkeypatch.delenv("EVAL_CASE_ID", raising=False)
    monkeypatch.delenv("EVAL_REPETITION", raising=False)

    KubeAgentsHarness().run("go")
    KubeAgentsHarness().run("go")

    first, second = (s["conversation"] for s in stub_gateway.submissions)
    assert first != second
    for key in (first, second):
        run, case, rep = key.split(inject.KEY_SEPARATOR)
        assert run.startswith(harness._RUN_ID_PREFIX)
        assert case == harness._EVAL_CASE_FALLBACK
        assert rep == harness._EVAL_REPETITION_FALLBACK
    assert stub_gateway.submissions[0]["messageId"] == first


def test_a_pinned_conversation_id_never_reaches_the_inject_key(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT_CONVERSATION_ID pins the api path's conversation. On this path the
    run id is the first segment of the message id the door dedupes on, so a
    pinned one would have the door answer a rerun with a previous invocation's
    task and replay its terminal as this run's. It is minted fresh, always."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")
    monkeypatch.setattr(harness, "_mint_run_id", REAL_MINT_RUN_ID)
    monkeypatch.setenv("AGENT_CONVERSATION_ID", "pinned-from-yesterday")

    result = KubeAgentsHarness().run("go")

    run = str(result.metadata["run_id"])
    assert run != "pinned-from-yesterday"
    assert run.startswith(harness._RUN_ID_PREFIX)
    assert stub_gateway.submissions[0]["messageId"].startswith(run + inject.KEY_SEPARATOR)


def test_the_preflight_read_precedes_the_post(stub_gateway: _StubGatewayServer) -> None:
    """The budget floor and the inject-only fact are learned from a read of the
    fresh conversation before anything is started -- a pure read, so asking
    mints nothing."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    KubeAgentsHarness().run("go")

    assert stub_gateway.calls[:2] == ["preflight", "submit"]
    preflight = stub_gateway.polls[0]
    assert preflight["probe"] and not preflight["task"]


# --------------------------------------------------------------------------
# Classification: infrastructure versus graded.


def test_a_task_nothing_executed_is_infrastructure(stub_gateway: _StubGatewayServer) -> None:
    """The classification the harness makes from the read rather than from a
    clock of its own: the record holds the task, its stream has no event at
    all, and it is older than the gateway's grace. Nobody took it -- an
    install with no executor -- and that is not the agent's answer. Nothing
    is sent to find out: no message. The cancel comes after the read, names
    the task, and changes nothing about the verdict: the submission is still
    on the bus for a bridge that binds later, and the cancel bounds that run."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = [""]
    stub_gateway.probe_age_seconds = GRACE_SECONDS + 1

    started = time.monotonic()
    result = KubeAgentsHarness().run("nobody is listening")
    elapsed = time.monotonic() - started

    assert infra(result)
    assert "no executor took task" in result.errors[0]
    assert "a cancel naming the task was published" in result.errors[0]
    # Never the agent's answer: AgentResult.errored would put this text in
    # front of the judge as the reply.
    assert result.output == ""
    # The verdict came from the first read that showed it, not from a
    # deadline thirty minutes out -- and the cancel did not wait on a settle.
    assert elapsed < 10, elapsed
    assert len(stub_gateway.submissions) == 1
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]
    assert stub_gateway.calls.index("probe") < stub_gateway.calls.index("cancel")


def test_a_never_started_task_already_detached_is_not_cancelled_again(
    stub_gateway: _StubGatewayServer,
) -> None:
    """The record already carries a published cancel (detached): no second one
    is sent, and the record says a stop was pending rather than claiming a
    cancel this run never published."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = [""]
    stub_gateway.probe_age_seconds = GRACE_SECONDS + 1
    stub_gateway.probe_detached = True

    result = KubeAgentsHarness().run("nobody is listening")

    assert infra(result)
    assert "no executor took task" in result.errors[0]
    assert "a stop was already pending" in result.errors[0]
    assert "was published" not in result.errors[0]
    assert not stub_gateway.cancels


def test_a_cancel_the_door_did_not_publish_is_not_recorded_as_published(
    stub_gateway: _StubGatewayServer,
) -> None:
    """A 200 from the cancel route says the door answered, not that a cancel
    reached the bus: the gateway refuses a task the conversation never held
    and one whose publish failed, and posts a line saying so. Recording those
    as published would tell a reader a stray run was bounded while it runs."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = [""]
    stub_gateway.probe_age_seconds = GRACE_SECONDS + 1
    stub_gateway.cancel_published = False

    result = KubeAgentsHarness().run("nobody is listening")

    assert infra(result)
    assert "no executor took task" in result.errors[0]
    assert "could not be sent" in result.errors[0]
    assert "was published" not in result.errors[0]
    # It was still attempted: not sending one would leave the submission on
    # the bus with nothing having tried to bound it.
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]


def test_a_graded_timeout_whose_cancel_did_not_go_says_so(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The overrun line on a graded timeout says how the stray was bounded,
    read from the door: a cancel the gateway refused or could not publish
    leaves the task holding its bridge slot until the bridge's own deadline,
    and a record that said "cancelled" would tell a reader it was bounded."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.cancel_published = False
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert result.output == "partial findings"
    assert not infra(result)
    overrun = next(e for e in result.errors if "did not reach a terminal state" in e)
    assert "no cancel was published" in overrun
    assert "cancelled" not in overrun
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]


def test_a_queued_task_whose_cancel_did_not_go_says_so(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queued record the same: the bridge was asked to drop the task from
    its queue only if the cancel reached the bus."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = ["submitted"]
    stub_gateway.cancel_published = False
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("wait in line")

    assert infra(result)
    assert "sat queued" in result.errors[0]
    assert "no cancel was published" in result.errors[0]
    assert "cancelled" not in result.errors[0]
    assert stub_gateway.cancels


def test_a_transport_that_dies_after_the_accept_still_cancels_the_task(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exchange gives up when the gateway cannot be read at all, and by
    then the task is running on the bridge. Left alone it holds a concurrency
    slot until the bridge's own deadline and the units behind it queue, so the
    harness cancels on the way out -- best effort, over the transport that
    just failed."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)
    # Outside the retry set, so the first read after the accept raises at
    # once. Bounded to one failure so the preflight read, which precedes the
    # POST, still succeeds and there is a task to abandon.
    stub_gateway.poll_status = 500
    stub_gateway.poll_failures = 1

    result = KubeAgentsHarness().run("take your time")

    assert infra(result)
    assert len(stub_gateway.submissions) == 1
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]
    assert "was published" in result.errors[0]


def test_a_task_whose_accept_reply_was_lost_is_still_cancelled_by_name(
    stub_gateway: _StubGatewayServer,
) -> None:
    """The door accepts the POST and the tunnel dies before the reply, on
    every attempt the retry set allows, so this side never learns the task
    id -- and the task is running all the same, because the door finishes a
    claimed turn whether or not its client is there. The abandon reads the
    conversation once, takes the active task's id off the probe, and cancels
    by name, rather than leaving a task it never heard of on the bridge."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)
    stub_gateway.dropped_replies = harness._MAX_TRANSPORT_FAILURES

    result = KubeAgentsHarness().run("take your time")

    assert infra(result)
    assert len(stub_gateway.submissions) == harness._MAX_TRANSPORT_FAILURES
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]
    assert f"a cancel naming task {stub_gateway.task_id} was published" in result.errors[0]


def test_a_lost_accept_reply_whose_recovery_read_also_fails_says_so(
    stub_gateway: _StubGatewayServer,
) -> None:
    """The same loss, and the read that would recover the id fails too: the
    record says no id is known and that a started task was left running,
    rather than the bare exchange failure, and no unnamed cancel is sent."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)
    stub_gateway.dropped_replies = harness._MAX_TRANSPORT_FAILURES
    # Every read after the first accept fails -- the retries' preflights and
    # the recovery read alike, which is a door gone dark -- while the
    # preflight before the first POST, which precedes the accept, succeeds.
    stub_gateway.poll_status = 500
    stub_gateway.poll_failures = 2 * harness._MAX_TRANSPORT_FAILURES

    result = KubeAgentsHarness().run("take your time")

    assert infra(result)
    assert not stub_gateway.cancels, "a cancel was sent with no task id to name"
    assert "no task id is known for it" in result.errors[0]
    assert "left running" in result.errors[0]


def test_a_task_inside_the_grace_is_still_waited_for(stub_gateway: _StubGatewayServer) -> None:
    """The same read inside the grace is not a verdict: a first event that is
    merely late may still arrive, so the harness keeps polling."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = ["", "", "working"]
    stub_gateway.probe_age_seconds = 0
    # Finish only after every scripted state was read, so the run reaches the
    # in-grace reads however slow the runner is.
    stub_gateway.finish_after_active_reads = len(stub_gateway.executor_states)
    stub_gateway.on_finish = completed_transcript(stub_gateway.task_id, "late but fine")[2:]
    result = KubeAgentsHarness().run("patience")

    assert result.output == "late but fine"
    assert not infra(result)


def test_a_failed_task_is_graded_rather_than_classified(
    stub_gateway: _StubGatewayServer,
) -> None:
    """A task an executor took and ended `failed` for the persona's own reason
    is the agent's outcome. It stays in front of the judge with the terminal
    and its reason on errors."""
    stub_gateway.entries = [
        entry(1, inject.ENTRY_TASK, taskId=stub_gateway.task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_POST, text="❌ failed — the cluster is unreachable", messageId=RESULT_ID),
        entry(4, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="failed",
              source=inject.TERMINAL_SOURCE_EXECUTOR,
              reason="reason: hermes-exited-nonzero - exit status 1"),
    ]

    result = KubeAgentsHarness().run("break")

    assert result.metadata["terminal_state"] == "failed"
    assert result.metadata["reason_token"] == "hermes-exited-nonzero"
    assert "the cluster is unreachable" in result.output
    assert any("ended failed (reason: hermes-exited-nonzero)" in e for e in result.errors)
    assert not infra(result)


@pytest.mark.parametrize("token", sorted(inject.INFRASTRUCTURE_REASONS))
def test_an_executors_own_failure_is_infrastructure(
    stub_gateway: _StubGatewayServer, token: str
) -> None:
    """A failed terminal is not always the persona's failure. The bridge's and
    the worker adapter's own reasons say the executor broke around the task,
    which is the same class as an exhausted transport retry."""
    stub_gateway.entries = [
        entry(1, inject.ENTRY_TASK, taskId=stub_gateway.task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_POST, text="❌ failed — detail here", messageId=RESULT_ID),
        entry(4, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="failed",
              source=inject.TERMINAL_SOURCE_EXECUTOR, reason=f"reason: {token} - detail here"),
    ]

    result = KubeAgentsHarness().run("go")

    assert infra(result)
    assert token in result.errors[0]
    assert result.output == ""


# The bridge's own terminals, verbatim in shape (a2a/hermes-bridge/api.go):
# a model provider's 500 once Hermes's retries ran out (#9785), today's
# dropped connection, and a turn the agent itself failed.
_PROVIDER_ERROR_TERMINAL = (
    "reason: hermes-provider-error - HTTP 200, turn failed; session: a2a-ctx-1; "
    "error: HTTP 500: Internal error encountered."
)
_UNREACHABLE_TERMINAL = (
    "reason: hermes-api-unreachable - Post \"http://127.0.0.1:8642/v1/chat/completions\": EOF; session: a2a-ctx-1"
)
_AGENT_FAILED_TERMINAL = "reason: hermes-api-failed - HTTP 200, turn failed; session: a2a-ctx-1; error: tool error"


def _suite_of_one_case(
    stub_gateway: _StubGatewayServer, make_run: Any, write_task: Any, terminal: str
) -> scoring.SuiteVerdict:
    """Every repetition of one admitted case ends on ``terminal``: the
    harness's real result for it, through the real case and suite verdicts."""
    from kube_agents_bench.cases import load_case

    stub_gateway.entries = [
        entry(1, inject.ENTRY_TASK, taskId=stub_gateway.task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_POST, text="❌ failed — detail here", messageId=RESULT_ID),
        entry(4, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="failed",
              source=inject.TERMINAL_SOURCE_EXECUTOR, reason=terminal),
    ]
    result = KubeAgentsHarness().run("go")

    def as_recorded(rec: dict[str, Any]) -> None:
        # What results.json carries for this repetition: the harness's
        # errors and output, with the judge's 0.0 for the empty answer.
        rec["errors"] = list(result.errors)
        rec["actual_output"] = result.output
        for metric in rec["scores"]:
            rec["scores"][metric] = 0.0

    spec = load_case(write_task("case-a", {
        "id": "case-a",
        "name": "Case A",
        "domain": "obtainability",
        "infrastructure": {"deployer": "tofu"},
        "verification_spec": [{"report_contains": {"phrases": ["x"]}}],
    }))
    case = scoring.grade_case(spec, [make_run(mutate=as_recorded) for _ in range(3)], admitted=True)
    return scoring.grade_suite([case.to_dict()])


def test_a_case_lost_to_provider_errors_is_not_evaluated_like_one_lost_to_the_dropped_connection(
    stub_gateway: _StubGatewayServer, make_run: Any, write_task: Any
) -> None:
    """A model provider's 500 used to drop the connection (hermes-api-unreachable);
    it now ends hermes-provider-error. A case whose every repetition ends that
    way is NOT EVALUATED and not green, so it blocks the smoke exactly as the
    dropped connection did: never passed, never skipped."""
    provider = _suite_of_one_case(stub_gateway, make_run, write_task, _PROVIDER_ERROR_TERMINAL)
    dropped = _suite_of_one_case(stub_gateway, make_run, write_task, _UNREACHABLE_TERMINAL)

    assert provider.outcome == scoring.SUITE_OUTCOME_NOT_EVALUATED
    assert not provider.green
    assert provider.not_evaluated == ["case-a"]
    assert any("evaluated nothing" in r for r in provider.reasons)
    assert (provider.outcome, provider.green, provider.not_evaluated, provider.reasons) == (
        dropped.outcome, dropped.green, dropped.not_evaluated, dropped.reasons
    )


def test_a_case_the_agent_failed_on_every_repetition_is_graded_not_excused(
    stub_gateway: _StubGatewayServer, make_run: Any, write_task: Any
) -> None:
    """hermes-api-failed is the agent's own failure: the case is graded and
    red, not lost to infrastructure, and the suite is not excused."""
    verdict = _suite_of_one_case(stub_gateway, make_run, write_task, _AGENT_FAILED_TERMINAL)

    assert verdict.outcome == scoring.SUITE_OUTCOME_RED
    assert verdict.not_evaluated == []
    assert not any("infrastructure" in r for r in verdict.reasons), verdict.reasons


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("rejected", "reason: no-text-parts - the submission message carries nothing"),
        ("canceled", "reason: canceled-before-start"),
    ],
    ids=["rejected", "canceled-before-start"],
)
def test_a_task_that_never_ran_is_infrastructure(
    stub_gateway: _StubGatewayServer, state: str, reason: str
) -> None:
    """A rejected submission and a task cancelled out of the bridge's queue
    both ended before anything ran. Neither is an answer."""
    stub_gateway.entries = [
        entry(1, inject.ENTRY_TASK, taskId=stub_gateway.task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state=state,
              source=inject.TERMINAL_SOURCE_EXECUTOR, reason=reason),
    ]

    result = KubeAgentsHarness().run("go")

    assert infra(result)
    assert result.output == ""


def test_an_unknown_reason_is_graded(stub_gateway: _StubGatewayServer) -> None:
    """A reason this side does not know, or no reason at all, is the persona's
    failure until an executor definition says otherwise."""
    stub_gateway.entries = [
        entry(1, inject.ENTRY_TASK, taskId=stub_gateway.task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="failed",
              source=inject.TERMINAL_SOURCE_EXECUTOR, reason="something new went wrong"),
    ]

    result = KubeAgentsHarness().run("go")

    assert not infra(result)
    assert result.metadata["reason_token"] is None
    assert any("ended failed (reason: no reason given)" in e for e in result.errors)


def test_a_submission_the_gateway_refuses_is_infrastructure(
    stub_gateway: _StubGatewayServer,
) -> None:
    """No task means no agent saw the prompt. The commonest cause is an author
    the principal map does not carry, which is a misconfigured install rather
    than a bad answer -- and it must not be retried, because the answer cannot
    change."""
    stub_gateway.accept_submissions = False
    stub_gateway.refusal_code = inject.REFUSAL_UNVERIFIED_AUTHOR
    stub_gateway.refusal_note = "an author the principal map does not know"

    result = KubeAgentsHarness().run("who am I?")

    assert infra(result)
    assert "the gateway refused the injection" in result.errors[0]
    assert "principal map" in result.errors[0]
    assert result.output == ""
    assert len(stub_gateway.submissions) == 1


def test_a_gateway_declared_terminal_is_infrastructure(
    stub_gateway: _StubGatewayServer,
) -> None:
    """"The task failed" and "the gateway could not put the task on the bus"
    are the same state and opposite meanings. Grading the second scores a bus
    outage against the agent."""
    stub_gateway.entries = [
        entry(1, inject.ENTRY_TASK, taskId=stub_gateway.task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_EDIT, text="❌ could not reach the bus; try again",
              messageId=PLACEHOLDER_ID),
        entry(4, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="failed",
              source=inject.TERMINAL_SOURCE_GATEWAY),
    ]

    result = KubeAgentsHarness().run("go")

    assert infra(result)
    assert "failed to publish the submission" in result.errors[0]
    assert "never reached the bus" in result.errors[0]
    assert result.output == ""


@pytest.mark.parametrize(
    ("refusal", "phrase"),
    [
        (inject.REFUSAL_UNVERIFIED_AUTHOR, "refused the injection"),
        (inject.REFUSAL_PUBLISH_FAILED, "failed to publish the submission"),
        (inject.REFUSAL_NO_TASK, "answered the turn without starting a task"),
        (inject.REFUSAL_NO_ANSWER, "did not say what it did with the prompt"),
        ("", "started no task for the prompt"),
    ],
)
def test_each_refusal_says_which_thing_is_broken(
    stub_gateway: _StubGatewayServer, refusal: str, phrase: str
) -> None:
    """Every refusal is infrastructure, and each names a different broken
    thing: an author the map does not carry, a bus the gateway could not
    reach, a message that landed as a steer, a gateway that said nothing. The
    code is what the harness branches on -- the note beside it is the
    gateway's prose and is free to change -- and an unknown code still reads
    as "nothing ran". None of them is retried: the door answers a repeat of
    the same message id with the same refusal."""
    stub_gateway.accept_submissions = False
    stub_gateway.refusal_code = refusal

    result = KubeAgentsHarness().run("go")

    assert infra(result)
    assert phrase in result.errors[0]
    assert result.output == ""
    assert len(stub_gateway.submissions) == 1
    assert not stub_gateway.cancels
    # The door answered without a task, so nothing was left running and the
    # record must not say the POST went unanswered.
    assert "was left running" not in result.errors[0]
    assert "nothing is left running" in result.errors[0]


# --------------------------------------------------------------------------
# The transport retry and the door's dedupe.


def test_an_unreachable_gateway_is_infrastructure_after_its_retries(
    stub_gateway: _StubGatewayServer,
) -> None:
    """A 503 clears on its own, so it is retried; exhausting the retries is
    the run class, not an answer. Every POST was answered, with an error, so
    no task was started: the record says so, and nothing reads the
    conversation looking for one."""
    stub_gateway.submit_status = 503

    result = KubeAgentsHarness().run("hello")

    assert infra(result)
    assert len(stub_gateway.submissions) == harness._MAX_TRANSPORT_FAILURES
    assert "nothing is left running" in result.errors[0]
    # One preflight read per attempt, and no recovery read after them.
    assert len(stub_gateway.polls) == harness._MAX_TRANSPORT_FAILURES


@pytest.mark.parametrize("status", sorted(inject.RETRYABLE_STATUSES))
def test_a_retried_post_carries_the_same_body_and_is_deduped(
    stub_gateway: _StubGatewayServer, status: int
) -> None:
    """The retry is the same message: same body, same message id. The door
    answers a repeat with the task the first POST started, so a retry that
    reached the gateway after all cannot become a steer on the running
    task."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")
    stub_gateway.submit_status = status
    stub_gateway.submit_failures = 1
    # The first POST was accepted at the door before the reply was lost.
    stub_gateway.accepted_ids.append(CONVERSATION)

    result = KubeAgentsHarness().run("hello")

    assert result.output == "done"
    assert len(stub_gateway.submissions) == 2
    assert stub_gateway.submissions[0] == stub_gateway.submissions[1]
    assert stub_gateway.submissions[1]["messageId"] == CONVERSATION


def test_a_transport_failure_after_the_accept_rejoins_the_same_wait(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A poll lost mid-task -- the port-forward dropping, a 5xx from the door
    -- is retried without a second POST, the fold is rebuilt from the start
    of the conversation, and the retry rejoins the budget already running
    rather than starting a new one. A budget that restarted would triple a
    30-minute run's ceiling on two dropped polls."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.poll_status = 503
    stub_gateway.poll_failures = 2
    # A second into the task, so the polls before and after the failures
    # visibly ask the gateway to wait for different remainders.
    stub_gateway.poll_fail_after_seconds = 1.0
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "3")

    result = KubeAgentsHarness().run("take your time")

    assert stub_gateway.failed_polls == 2
    assert len(stub_gateway.submissions) == 1, "the retry re-sent the prompt"
    assert result.output == "partial findings"
    assert any("did not reach a terminal state" in e for e in result.errors)
    assert not infra(result)
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]
    failed_at = max(i for i, p in enumerate(stub_gateway.polls) if p["failed"])
    # The read below indexes back past the two failures to the last poll
    # that succeeded. That poll has to be one of the task's own: the
    # preflight read never fails (the stub fails GETs only after the accept)
    # and asks for no wait, so a first task poll that landed after the
    # failure instant would put the preflight there and fail the clock
    # comparison below for the wrong reason.
    before = stub_gateway.polls[failed_at - 2]
    assert before["task"] == stub_gateway.task_id, (
        f"the poll before the failures is not the task's: {stub_gateway.polls}"
    )
    resumed = stub_gateway.polls[failed_at + 1]
    # Replayed from the start, so the deliverable posted before the drop is
    # in the fold again.
    assert resumed["after"] == 0
    # And on the original clock: the poll before the drop asked for the
    # whole remainder of a fresh budget, the one after it for what was left.
    assert before["wait"] == 2
    assert resumed["wait"] <= 1, f"the budget restarted: {resumed}"


def test_the_inject_port_forward_command_names_the_door(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tunnel the presubmit will use forwards the gateway's inject Service
    on the door's port, not the agent's own Service on its API port. A dropped
    remote port or a defaulted service keeps every stub-driven test green and
    surfaces only as an infrastructure classification on every unit of a run,
    so the command is pinned here."""
    monkeypatch.delenv("AGENT_CLUSTER_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_SERVICE_NAME", raising=False)
    monkeypatch.setenv("AGENT_NAMESPACE", "kubeagents-system")

    cmd = harness._port_forward_command(
        harness._INJECT_DEFAULT_LOCAL_PORT,
        harness._DEFAULT_AGENT_SERVICE_NAME + harness._INJECT_SERVICE_SUFFIX,
        harness._INJECT_REMOTE_PORT,
    )

    assert cmd == [
        "kubectl",
        "port-forward",
        "svc/platform-agent-a2a-inject",
        "28099:8099",
        "-n",
        "kubeagents-system",
    ]
    # The api path's call shape is unchanged by the two new parameters.
    assert harness._port_forward_command(4242)[2:4] == [
        "svc/platform-agent",
        f"4242:{harness.SERVICE_API_PORT}",
    ]


def _transport_failures(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The exchange's logged transport failures, each followed by one respawn while retries remain."""
    return [r.getMessage() for r in caplog.records if _TRANSPORT_FAILURE in r.getMessage()]


def test_an_own_tunnel_forwards_the_inject_service_and_respawns_it_on_a_drop(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With no ``AGENT_INJECT_URL`` the harness owns the tunnel: it forwards
    the inject Service on the door's port before the POST, and a poll lost
    mid-task respawns that same forward, never the api path's. The stub
    stands in for the far end of the tunnel on the local port, and the two
    forward functions are doubled so no kubectl is run."""
    monkeypatch.delenv("AGENT_INJECT_URL")
    monkeypatch.delenv("AGENT_INJECT_SERVICE", raising=False)
    monkeypatch.delenv("AGENT_SERVICE_NAME", raising=False)
    local_port = stub_gateway.server_address[1]
    monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(local_port))
    established: list[tuple[int, str | None, int]] = []
    respawned: list[tuple[int, str | None, int]] = []

    def _ensure(port: int, *, service: str | None = None, remote_port: int = harness.SERVICE_API_PORT) -> None:
        established.append((port, service, remote_port))

    def _reset(port: int, *, service: str | None = None, remote_port: int = harness.SERVICE_API_PORT) -> None:
        respawned.append((port, service, remote_port))

    monkeypatch.setattr(harness, "_ensure_port_forward", _ensure)
    monkeypatch.setattr(harness, "_reset_port_forward", _reset)
    # No Lease on this install: the door's Service, as every unelected
    # gateway serves it.
    asked: list[tuple[str, str]] = []

    def _no_lease(agent_service: str, service: str) -> str:
        asked.append((agent_service, service))
        return f"svc/{service}"

    monkeypatch.setattr(harness, "_gateway_door_target", _no_lease)
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.poll_status = 503
    stub_gateway.poll_failures = 1
    stub_gateway.poll_fail_after_seconds = 0.5
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    with caplog.at_level(logging.WARNING, logger=harness._log.name):
        result = KubeAgentsHarness().run("take your time")

    door = (local_port, "svc/platform-agent-a2a-inject", harness._INJECT_REMOTE_PORT)
    failures = _transport_failures(caplog)
    assert len(respawned) == len(failures), "one respawn per transport failure"
    assert sum(_SCRIPTED_503 in f for f in failures) == 1
    assert established == [door]
    # One respawn for the 503; a connection a loaded host drops is retried
    # with another, to the same door and never the api path's.
    assert respawned[:1] == [door]
    assert set(respawned) == {door}
    assert asked == [("platform-agent", "platform-agent-a2a-inject")] * (1 + len(respawned))
    assert stub_gateway.failed_polls == 1
    assert len(stub_gateway.submissions) == 1
    assert result.output == "partial findings"
    assert not infra(result)


def test_a_respawn_after_a_standbys_503_forwards_to_the_new_holder(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Behind an elected gateway the tunnel goes to the Lease holder's pod,
    and the holder is read again on each respawn: a 503 from a standby (the
    lease moved, or the first read was stale) is retried against the replica
    that holds it now, not the same pod or the Service."""
    monkeypatch.delenv("AGENT_INJECT_URL")
    monkeypatch.delenv("AGENT_INJECT_SERVICE", raising=False)
    monkeypatch.delenv("AGENT_SERVICE_NAME", raising=False)
    local_port = stub_gateway.server_address[1]
    monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(local_port))
    targets: list[str | None] = []

    def _forward(port: int, *, service: str | None = None, remote_port: int = harness.SERVICE_API_PORT) -> None:
        targets.append(service)

    monkeypatch.setattr(harness, "_ensure_port_forward", _forward)
    monkeypatch.setattr(harness, "_reset_port_forward", _forward)
    # The lease stays on b once it moves: a further respawn (a connection a
    # loaded host drops, retried like the 503) reads b again.
    holders = itertools.chain(["pod/platform-agent-a2a-gateway-a"], itertools.repeat("pod/platform-agent-a2a-gateway-b"))
    monkeypatch.setattr(harness, "_gateway_door_target", lambda agent_service, service: next(holders))
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.poll_status = 503
    stub_gateway.poll_failures = 1
    stub_gateway.poll_fail_after_seconds = 0.5
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    with caplog.at_level(logging.WARNING, logger=harness._log.name):
        result = KubeAgentsHarness().run("take your time")

    failures = _transport_failures(caplog)
    assert len(targets) - 1 == len(failures), "one respawn per transport failure"
    assert sum(_SCRIPTED_503 in f for f in failures) == 1
    assert targets[:2] == ["pod/platform-agent-a2a-gateway-a", "pod/platform-agent-a2a-gateway-b"]
    assert set(targets[2:]) <= {"pod/platform-agent-a2a-gateway-b"}, "a respawn went back to the old holder"
    assert result.output == "partial findings"
    assert not infra(result)


@pytest.mark.parametrize(
    ("owned", "want_reset"),
    [
        # An earlier exchange's tunnel still goes to the old holder, now a
        # standby: replaced on this exchange's first spawn.
        ("pod/platform-agent-a2a-gateway-a", True),
        # Already where the lease points: kept.
        ("pod/platform-agent-a2a-gateway-b", False),
        # No tunnel of this process's own on the port: established as usual.
        (None, False),
    ],
)
def test_a_first_spawn_replaces_an_owned_tunnel_aimed_at_an_old_holder(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, owned: str | None, want_reset: bool
) -> None:
    monkeypatch.delenv("AGENT_INJECT_URL")
    monkeypatch.delenv("AGENT_INJECT_SERVICE", raising=False)
    monkeypatch.delenv("AGENT_SERVICE_NAME", raising=False)
    local_port = stub_gateway.server_address[1]
    monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(local_port))
    calls: list[tuple[str, str | None]] = []

    def _ensure(port: int, *, service: str | None = None, remote_port: int = harness.SERVICE_API_PORT) -> None:
        calls.append(("ensure", service))

    def _reset(port: int, *, service: str | None = None, remote_port: int = harness.SERVICE_API_PORT) -> None:
        calls.append(("reset", service))

    monkeypatch.setattr(harness, "_ensure_port_forward", _ensure)
    monkeypatch.setattr(harness, "_reset_port_forward", _reset)
    monkeypatch.setattr(harness, "_owned_forward_target", lambda port: owned)
    monkeypatch.setattr(harness, "_gateway_door_target", lambda agent_service, service: "pod/platform-agent-a2a-gateway-b")
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    result = KubeAgentsHarness().run("hello")

    assert calls[0] == ("reset" if want_reset else "ensure", "pod/platform-agent-a2a-gateway-b")
    assert not infra(result)


def test_the_owned_target_is_what_this_process_spawned() -> None:
    port = 41234
    with harness._PF_LOCK:
        harness._PF_TARGETS[port] = "pod/x"
    try:
        # A target with no live process of ours: not owned.
        assert harness._owned_forward_target(port) is None
        with harness._PF_LOCK:
            harness._PF_PROCESSES[port] = object()  # type: ignore[assignment]
        assert harness._owned_forward_target(port) == "pod/x"
    finally:
        with harness._PF_LOCK:
            harness._PF_TARGETS.pop(port, None)
            harness._PF_PROCESSES.pop(port, None)


class _LiveForward:
    """Stands in for a ``kubectl port-forward`` this process spawned and that is still running."""

    def poll(self) -> None:
        return None

    def terminate(self) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _no_kubectl(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    spawned: list[list[str]] = []

    def _popen(cmd: list[str], **kwargs: Any) -> None:
        spawned.append(cmd)
        raise AssertionError(f"kubectl spawned: {cmd}")

    monkeypatch.setattr(harness.subprocess, "Popen", _popen)
    return spawned


def test_a_listener_this_run_did_not_open_on_the_inject_port_never_sees_the_token(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another session's port-forward on the inject tunnel's port reaches that
    session's install. With no ``AGENT_INJECT_URL`` naming it, the run refuses
    it before any request, so this run's bearer token never reaches it."""
    monkeypatch.delenv("AGENT_INJECT_URL")
    local_port = stub_gateway.server_address[1]
    monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(local_port))
    monkeypatch.setattr(harness, "_gateway_door_target", lambda agent_service, service: f"svc/{service}")
    spawned = _no_kubectl(monkeypatch)
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    result = KubeAgentsHarness().run("hello")

    assert stub_gateway.seen_authorization == []
    assert infra(result)
    assert str(local_port) in result.errors[0]
    assert "AGENT_INJECT_LOCAL_PORT" in result.errors[0]
    assert "AGENT_INJECT_URL" in result.errors[0]
    assert spawned == []


def test_a_listener_named_by_the_inject_url_is_still_used(stub_gateway: _StubGatewayServer) -> None:
    """``AGENT_INJECT_URL`` is how a caller rides a listener on purpose."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    result = KubeAgentsHarness().run("hello")

    assert result.output == "done"
    assert not infra(result)


@pytest.mark.parametrize(
    ("port_env", "url_env", "remote_port"),
    [
        ("AGENT_INJECT_LOCAL_PORT", "AGENT_INJECT_URL", harness._INJECT_REMOTE_PORT),
        ("AGENT_A2A_DOOR_LOCAL_PORT", "AGENT_A2A_DOOR_URL", harness.a2a_door.REMOTE_PORT),
        ("AGENT_LOCAL_PORT", "AGENT_URL", harness.SERVICE_API_PORT),
    ],
)
def test_a_token_doors_port_held_by_another_listener_is_refused(
    monkeypatch: pytest.MonkeyPatch, port_env: str, url_env: str, remote_port: int
) -> None:
    spawned = _no_kubectl(monkeypatch)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        monkeypatch.setenv(port_env, str(port))

        with pytest.raises(RuntimeError) as refused:
            harness._ensure_port_forward(port, service="svc/door", remote_port=remote_port)

    assert str(port) in str(refused.value)
    assert port_env in str(refused.value)
    assert url_env in str(refused.value)
    assert spawned == []


def test_a_token_doors_port_held_by_this_runs_own_forward_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    spawned = _no_kubectl(monkeypatch)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(port))
        with harness._PF_LOCK:
            harness._PF_PROCESSES[port] = _LiveForward()  # type: ignore[assignment]
        try:
            harness._ensure_port_forward(port, service="svc/door", remote_port=harness._INJECT_REMOTE_PORT)
        finally:
            with harness._PF_LOCK:
                harness._PF_PROCESSES.pop(port, None)

    assert spawned == []


class _RecordingApi(http.server.BaseHTTPRequestHandler):
    """An agent API listener that records each request's bearer and closes
    the connection unanswered, as a forward to a dead pod does."""

    authorizations: list[str] = []

    def do_POST(self) -> None:  # noqa: N802
        type(self).authorizations.append(self.headers.get("Authorization", ""))
        self.close_connection = True

    do_GET = do_POST

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def recording_api(monkeypatch: pytest.MonkeyPatch) -> Generator[http.server.HTTPServer, None, None]:
    _RecordingApi.authorizations = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RecordingApi)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AGENT_TRANSPORT", "api")
    monkeypatch.delenv("AGENT_URL", raising=False)
    monkeypatch.setenv("PLATFORM_AGENT_TOKEN", "api-token")
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def test_a_listener_this_run_did_not_open_on_the_api_port_never_sees_the_token(
    recording_api: http.server.HTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another session's port-forward on ``AGENT_LOCAL_PORT`` reaches that
    session's install. The run refuses it on the first establish, without
    retrying, and points at ``AGENT_URL``, the way to ride a listener on purpose."""
    port = recording_api.server_port
    monkeypatch.setenv("AGENT_LOCAL_PORT", str(port))
    spawned = _no_kubectl(monkeypatch)
    establishes: list[int] = []
    real_ensure = harness._ensure_port_forward

    def _ensure(local_port: int, **kwargs: Any) -> None:
        establishes.append(local_port)
        real_ensure(local_port, **kwargs)

    monkeypatch.setattr(harness, "_ensure_port_forward", _ensure)

    result = KubeAgentsHarness().run("hello")

    assert _RecordingApi.authorizations == []
    assert infra(result)
    assert str(port) in result.errors[0]
    assert "AGENT_URL" in result.errors[0]
    assert establishes == [port]
    assert spawned == []


def test_an_api_forward_that_dies_mid_run_sends_nothing_to_whoever_took_the_port(
    recording_api: http.server.HTTPServer, monkeypatch: pytest.MonkeyPatch, fake_kubectl: Callable[..., _FakeKubectl]
) -> None:
    """This run's kubectl exits during the opening turn, and another listener
    holds the port by the retry. The retry must not carry the token there:
    the run ends infrastructure, not an errored answer."""
    port = _free_port()
    monkeypatch.setenv("AGENT_LOCAL_PORT", str(port))
    fake_kubectl(port, recording_api.server_port, dead=lambda: bool(_RecordingApi.authorizations))

    result = KubeAgentsHarness().run("hello")

    assert _RecordingApi.authorizations == ["Bearer api-token"]
    assert infra(result)
    assert "AGENT_URL" in result.errors[0]
    assert result.output == ""


def test_a_tunnel_replaced_mid_run_by_another_listener_gets_no_further_requests(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This run's forward dies mid-task and another listener now holds the
    port. The respawn refuses it, and the run stops sending its token there:
    no retried read, and no cancel on the way out."""
    monkeypatch.delenv("AGENT_INJECT_URL")
    local_port = stub_gateway.server_address[1]
    monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(local_port))
    monkeypatch.setattr(harness, "_gateway_door_target", lambda agent_service, service: f"svc/{service}")
    spawned = _no_kubectl(monkeypatch)
    # The run's own forward, live at the start; the respawn tears it down,
    # and the stub left on the port is then a listener the run did not open.
    with harness._PF_LOCK:
        harness._PF_PROCESSES[local_port] = _LiveForward()  # type: ignore[assignment]
    requests_at_respawn: list[int] = []
    real_reset = harness._reset_port_forward

    def _reset(port: int, **kwargs: Any) -> None:
        requests_at_respawn.append(len(stub_gateway.seen_authorization))
        real_reset(port, **kwargs)

    monkeypatch.setattr(harness, "_reset_port_forward", _reset)
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")
    stub_gateway.poll_status = 503
    stub_gateway.poll_failures = 1
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    try:
        result = KubeAgentsHarness().run("take your time")
    finally:
        with harness._PF_LOCK:
            harness._PF_PROCESSES.pop(local_port, None)

    assert stub_gateway.failed_polls == 1
    assert len(requests_at_respawn) == 1
    assert len(stub_gateway.seen_authorization) == requests_at_respawn[0]
    assert infra(result)
    assert "AGENT_INJECT_LOCAL_PORT" in result.errors[0]
    assert spawned == []


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _RelayHandler(socketserver.BaseRequestHandler):
    """One relayed connection, piped both ways to the server's upstream."""

    server: _Relay

    def handle(self) -> None:
        with socket.create_connection(("127.0.0.1", self.server.upstream)) as upstream:
            back = threading.Thread(target=_pipe, args=(upstream, self.request), daemon=True)
            back.start()
            _pipe(self.request, upstream)
            back.join()


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while data := src.recv(65536):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class _Relay(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, port: int, upstream: int) -> None:
        super().__init__(("127.0.0.1", port), _RelayHandler)
        self.upstream = upstream


class _FakeKubectl:
    """``subprocess.Popen`` for ``kubectl port-forward``: it binds the local
    port with a relay to ``upstream`` and hands back a process that is live
    until ``dead()`` says otherwise. The relay outlives the process, which
    is the race under test: this run's forward exits, and another session's
    forward is listening on the port by the next request."""

    def __init__(self, upstream: int, dead: Callable[[], bool]) -> None:
        self.upstream, self.dead, self.relays = upstream, dead, []

    def __call__(self, cmd: list[str], **kwargs: Any) -> Any:
        relay = _Relay(int(cmd[3].split(":")[0]), self.upstream)
        threading.Thread(target=relay.serve_forever, daemon=True).start()
        self.relays.append(relay)
        kubectl = self

        class _Proc:
            returncode = 1

            def poll(self) -> int | None:
                return 1 if kubectl.dead() else None

            def terminate(self) -> None:
                pass

            def kill(self) -> None:
                pass

            def wait(self, timeout: float | None = None) -> int:
                return 1

        return _Proc()

    def close(self) -> None:
        for relay in self.relays:
            relay.shutdown()
            relay.server_close()


@pytest.fixture
def fake_kubectl(monkeypatch: pytest.MonkeyPatch) -> Generator[Callable[..., _FakeKubectl], None, None]:
    made: list[tuple[_FakeKubectl, int]] = []

    def _make(port: int, upstream: int, dead: Callable[[], bool]) -> _FakeKubectl:
        kubectl = _FakeKubectl(upstream, dead)
        monkeypatch.setattr(harness.subprocess, "Popen", kubectl)
        made.append((kubectl, port))
        return kubectl

    try:
        yield _make
    finally:
        for kubectl, port in made:
            kubectl.close()
            with harness._PF_LOCK:
                harness._PF_PROCESSES.pop(port, None)
                harness._PF_TARGETS.pop(port, None)


def test_a_request_after_this_runs_forward_died_never_reaches_whoever_took_the_port(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, fake_kubectl: Callable[..., _FakeKubectl]
) -> None:
    """This run's kubectl exits right after the door accepts the task, and
    another listener holds the port before the next read. Nothing after the
    submit may go there: the read would carry the token to whatever install
    that listener reaches."""
    monkeypatch.delenv("AGENT_INJECT_URL")
    port = _free_port()
    monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(port))
    monkeypatch.setattr(harness, "_gateway_door_target", lambda agent_service, service: f"svc/{service}")
    fake_kubectl(port, stub_gateway.server_address[1], dead=lambda: bool(stub_gateway.submissions))
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("hello")

    assert stub_gateway.calls[: stub_gateway.calls.index("submit") + 1] == stub_gateway.calls
    assert len(stub_gateway.seen_authorization) == len(stub_gateway.calls)
    assert infra(result)


class _RecordingDoor(http.server.BaseHTTPRequestHandler):
    authorizations: list[str] = []

    def do_POST(self) -> None:  # noqa: N802
        type(self).authorizations.append(self.headers.get("Authorization", ""))
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        out = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": {"id": "t-1", "kind": "task"}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args: Any) -> None:
        pass


def test_a_door_cancel_after_this_runs_forward_died_never_reaches_whoever_took_the_port(
    monkeypatch: pytest.MonkeyPatch, fake_kubectl: Callable[..., _FakeKubectl]
) -> None:
    """The cancel an abandoned door ask sends on the way out, over a tunnel
    whose kubectl has exited and whose port another listener now holds."""
    _RecordingDoor.authorizations = []
    far_end = http.server.HTTPServer(("127.0.0.1", 0), _RecordingDoor)
    threading.Thread(target=far_end.serve_forever, daemon=True).start()
    port = _free_port()
    monkeypatch.setenv("AGENT_A2A_DOOR_LOCAL_PORT", str(port))
    died: list[bool] = []
    fake_kubectl(port, far_end.server_port, dead=lambda: bool(died))
    try:
        KubeAgentsHarness()
        harness._ensure_port_forward(port, service="svc/platform-agent-a2a-door", remote_port=a2a_door.REMOTE_PORT)
        door = a2a_door.Door(f"http://127.0.0.1:{port}", "door-token", timeout=5)
        door.get("t-1")
        assert len(_RecordingDoor.authorizations) == 1, "the live forward carries the run's requests"
        died.append(True)

        with pytest.raises(a2a_door.DoorUnavailable):
            door.cancel("t-1")
    finally:
        far_end.shutdown()
        far_end.server_close()

    assert len(_RecordingDoor.authorizations) == 1


class _KubectlReads:
    """A stand-in for ``subprocess.run`` answering the three reads the door
    target takes: the Lease's holder, the door Service's selector, and the
    pods it selects."""

    def __init__(
        self,
        holder: str = "platform-agent-a2a-gateway-7d9f-abcde",
        lease_rc: int = 0,
        lease_stderr: str = "",
        raises: BaseException | None = None,
        selector: str = '{"app.kubernetes.io/component":"a2a-gateway","app.kubernetes.io/instance":"platform-agent"}',
        pods: str = "platform-agent-a2a-gateway-7d9f-abcde platform-agent-a2a-gateway-7d9f-fghij",
    ) -> None:
        self.holder, self.lease_rc, self.lease_stderr, self.raises = holder, lease_rc, lease_stderr, raises
        self.selector, self.pods = selector, pods
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(cmd)
        if self.raises is not None:
            raise self.raises
        if cmd[1:3] == ["get", "lease"]:
            return subprocess.CompletedProcess(cmd, self.lease_rc, stdout=self.holder if self.lease_rc == 0 else "", stderr=self.lease_stderr)
        if cmd[1:3] == ["get", "svc"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=self.selector, stderr="")
        if cmd[1:3] == ["get", "pods"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=self.pods, stderr="")
        raise AssertionError(f"unexpected kubectl {cmd}")


_SERVICE = "platform-agent-a2a-inject"
_HOLDER_POD = "pod/platform-agent-a2a-gateway-7d9f-abcde"


@pytest.mark.parametrize(
    ("reads", "want"),
    [
        (_KubectlReads(), _HOLDER_POD),
        # Released, or between leaders: nobody to point at.
        (_KubectlReads(holder=""), f"svc/{_SERVICE}"),
        # No Lease: an unelected gateway, every install before the operator renders one.
        (_KubectlReads(lease_rc=1, lease_stderr='Error from server (NotFound): leases.coordination.k8s.io "x" not found'), f"svc/{_SERVICE}"),
        # A read that failed answers nothing: the caller keeps what it has.
        (_KubectlReads(raises=OSError("kubectl not found")), None),
        (_KubectlReads(raises=subprocess.TimeoutExpired(["kubectl"], 15)), None),
        (_KubectlReads(lease_rc=1, lease_stderr='Error from server (Forbidden): leases "x" is forbidden'), None),
        # The tunnel carries the door's token: a holder that isn't one of the
        # gateway's own pods (a Lease written by something else) is not
        # trusted with it.
        (_KubectlReads(holder="some-other-pod"), f"svc/{_SERVICE}"),
        (_KubectlReads(selector=""), f"svc/{_SERVICE}"),
        (_KubectlReads(selector="not json"), f"svc/{_SERVICE}"),
        (_KubectlReads(pods=""), f"svc/{_SERVICE}"),
    ],
)
def test_the_door_target_is_a_gateway_pod_holding_the_lease_or_the_service(
    monkeypatch: pytest.MonkeyPatch, reads: _KubectlReads, want: str | None
) -> None:
    monkeypatch.delenv("AGENT_GATEWAY_LEASE", raising=False)
    monkeypatch.setenv("AGENT_NAMESPACE", "kubeagents-system")
    monkeypatch.setenv("AGENT_CLUSTER_CONTEXT", "ctx-1")
    monkeypatch.setattr(harness.subprocess, "run", reads)

    assert harness._gateway_door_target("platform-agent", _SERVICE) == want
    assert reads.commands[0] == [
        "kubectl",
        "get",
        "lease",
        "platform-agent-a2a-gateway",
        "-o",
        "jsonpath={.spec.holderIdentity}",
        "-n",
        "kubeagents-system",
        "--context",
        "ctx-1",
    ]
    if want == _HOLDER_POD:
        # The holder is checked against the pods the door's own Service selects.
        assert reads.commands[2][1:5] == [
            "get",
            "pods",
            "-l",
            "app.kubernetes.io/component=a2a-gateway,app.kubernetes.io/instance=platform-agent",
        ]


def test_a_lease_read_that_fails_for_another_reason_is_said(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A forbidden read answers nothing about where the door is, and says
    so: at two replicas the Service can land on the standby every time."""
    monkeypatch.setattr(
        harness.subprocess,
        "run",
        _KubectlReads(lease_rc=1, lease_stderr='Error from server (Forbidden): leases.coordination.k8s.io "x" is forbidden'),
    )
    with caplog.at_level(logging.WARNING, logger=harness._log.name):
        assert harness._gateway_door_target("platform-agent", _SERVICE) is None
    assert "Forbidden" in caplog.text


@pytest.mark.parametrize(
    ("owned", "want"),
    [
        # A failed read keeps the tunnel to the leader this process owns.
        ("pod/platform-agent-a2a-gateway-a", ("ensure", "pod/platform-agent-a2a-gateway-a")),
        # With none of its own, the Service.
        (None, ("ensure", "svc/platform-agent-a2a-inject")),
    ],
)
def test_a_failed_lease_read_keeps_the_owned_forward(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, owned: str | None, want: tuple[str, str]
) -> None:
    monkeypatch.delenv("AGENT_INJECT_URL")
    monkeypatch.delenv("AGENT_INJECT_SERVICE", raising=False)
    monkeypatch.delenv("AGENT_SERVICE_NAME", raising=False)
    monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(stub_gateway.server_address[1]))
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(harness, "_ensure_port_forward", lambda port, *, service=None, remote_port=0: calls.append(("ensure", service)))
    monkeypatch.setattr(harness, "_reset_port_forward", lambda port, *, service=None, remote_port=0: calls.append(("reset", service)))
    monkeypatch.setattr(harness, "_owned_forward_target", lambda port: owned)
    monkeypatch.setattr(harness, "_gateway_door_target", lambda agent_service, service: None)
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    result = KubeAgentsHarness().run("hello")

    assert calls[0] == want
    assert not infra(result)


def test_a_standbys_retry_after_is_waited_before_the_respawn(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A standby's 503 names how long the lease takes to change hands;
    retrying at once can spend the transport budget before the new leader
    serves."""
    monkeypatch.delenv("AGENT_INJECT_URL")
    monkeypatch.delenv("AGENT_INJECT_SERVICE", raising=False)
    monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(stub_gateway.server_address[1]))
    order: list[str] = []
    monkeypatch.setattr(harness, "_ensure_port_forward", lambda port, *, service=None, remote_port=0: order.append("ensure"))
    monkeypatch.setattr(harness, "_reset_port_forward", lambda port, *, service=None, remote_port=0: order.append("reset"))
    monkeypatch.setattr(harness, "_gateway_door_target", lambda agent_service, service: "pod/platform-agent-a2a-gateway-b")
    real_sleep = time.sleep

    def _sleep(seconds: float) -> None:
        order.append(f"sleep {seconds:g}")
        real_sleep(min(seconds, 0.01))

    monkeypatch.setattr(harness.time, "sleep", _sleep)
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.poll_status = 503
    stub_gateway.poll_retry_after = "2"
    stub_gateway.poll_failures = 1
    stub_gateway.poll_fail_after_seconds = 0.5
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert "sleep 2" in order and "reset" in order, order
    assert order.index("sleep 2") < order.index("reset"), order
    assert not infra(result)


@pytest.mark.parametrize(("header", "want"), [("2", 2.0), ("0", 0.0), ("Wed, 21 Oct 2015 07:28:00 GMT", None), ("-1", None)])
def test_a_retry_after_is_read_in_seconds(header: str, want: float | None) -> None:
    import email.message
    import urllib.error

    headers = email.message.Message()
    headers["Retry-After"] = header
    exc = urllib.error.HTTPError("http://x", 503, "Service Unavailable", headers, None)
    assert inject._retry_after(exc) == want


def test_a_resolved_target_is_forwarded_as_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pod target from the lease reaches kubectl unchanged, not as a
    Service named ``svc/pod/...``."""
    monkeypatch.delenv("AGENT_CLUSTER_CONTEXT", raising=False)
    monkeypatch.setenv("AGENT_NAMESPACE", "kubeagents-system")
    cmd = harness._port_forward_command(28099, "pod/platform-agent-a2a-gateway-7d9f-abcde", harness._INJECT_REMOTE_PORT)
    assert cmd[2:4] == ["pod/platform-agent-a2a-gateway-7d9f-abcde", "28099:8099"]


def test_a_status_outside_the_retry_set_is_not_retried(stub_gateway: _StubGatewayServer) -> None:
    """A 500 is a bug at the door and a 400 is this request being wrong;
    re-sending either only repeats it."""
    stub_gateway.submit_status = 500

    result = KubeAgentsHarness().run("hello")

    assert infra(result)
    assert len(stub_gateway.submissions) == 1


# --------------------------------------------------------------------------
# The deadline: one read, then the cancel.


def test_a_working_task_at_the_deadline_is_a_graded_timeout(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task the executor is working on at the budget is graded on what it
    produced, with the overrun on errors -- and the executor is asked to
    stop, after the read and never before it."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert result.metadata["terminal_state"] is None
    assert result.output == "partial findings"
    assert any("did not reach a terminal state" in e for e in result.errors)
    assert not infra(result)
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]
    assert stub_gateway.calls.index("probe") < stub_gateway.calls.index("cancel")


def test_a_queued_task_at_the_deadline_is_infrastructure(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bridge publishes submitted when it queues a task behind its
    concurrency cap and working only when it spawns. A task that only ever
    reached submitted by the budget never ran: infrastructure, and the
    cancel asks the bridge to drop it from the queue."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = ["submitted"]
    stub_gateway.on_cancel = [
        entry(3, inject.ENTRY_POST, text="🛑 cancel sent", messageId="inj-5"),
        entry(4, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="canceled",
              source=inject.TERMINAL_SOURCE_EXECUTOR, reason="reason: canceled-before-start"),
    ]
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("wait in line")

    assert infra(result)
    assert "sat queued" in result.errors[0]
    assert "BRIDGE_CONCURRENCY" in result.errors[0]
    assert result.output == ""
    assert stub_gateway.cancels
    assert stub_gateway.calls.index("probe") < stub_gateway.calls.index("cancel")


def test_a_parked_task_at_the_deadline_is_infrastructure(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An executor that takes a task past submitted and parks it (input-required,
    auth-required) without ever reaching working has not run it. Grading it
    would hand rung 3 a record with no working or final entry, which it
    refuses as not a run and reds the job over; so infrastructure, and the
    cancel bounds the parked task."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = ["submitted", "input-required"]
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("wait for input")

    assert infra(result)
    assert "was parked" in result.errors[0]
    assert "input-required" in result.errors[0]
    assert "sat queued" not in result.errors[0]
    assert result.output == ""
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]
    assert stub_gateway.calls.index("probe") < stub_gateway.calls.index("cancel")


def test_a_working_state_skipped_between_reads_is_still_a_graded_timeout(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read shows the stream's latest state, and working then
    input-required can land between two reads. The gateway says working was
    there (reachedWorking), so the task that ran and was then parked is the
    graded timeout, with working on the lifecycle before the parked state,
    rather than infrastructure with its output discarded."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    # Every poll already sees the parked state: working came and went
    # between the POST and the first read, and only the flag says so.
    stub_gateway.executor_states = ["input-required"]
    stub_gateway.probe_reached_working = True
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert not infra(result)
    assert result.output == "partial findings"
    assert any("did not reach a terminal state" in e for e in result.errors)
    assert "was parked" not in result.errors[0]
    assert result.metadata["executor_states"] == ["working", "input-required"]
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]


def test_a_task_parked_then_working_at_the_deadline_is_a_graded_timeout(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """working anywhere in the lifecycle starts the task, whatever state the
    executor parked it at first: the graded timeout, with the lifecycle on
    the record for the rung to read."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.executor_states = ["submitted", "input-required", "working"]
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert not infra(result)
    assert result.output == "partial findings"
    assert any("did not reach a terminal state" in e for e in result.errors)
    assert ("working", False) in status_entries(result)
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]


def test_a_queued_task_already_detached_is_infrastructure_not_graded(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task that only ever reached submitted never ran, whether or not
    someone else's cancel is already pending on its record. Graded, its
    record would carry a lone submitted entry and be blocked at rung 3 as a
    run that never happened -- which is the truth, said as infrastructure
    rather than as a verdict. No second cancel is sent."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = ["submitted"]
    stub_gateway.probe_detached = True
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("wait in line")

    assert infra(result)
    assert "sat queued" in result.errors[0]
    assert "a stop was already pending" in result.errors[0]
    assert not stub_gateway.cancels


def test_the_cancel_goes_through_the_route_not_the_stop_text(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gateway's stop phrase is an affordance for a human. A program
    reaching a control path through a phrase list breaks when the list
    changes, and cannot be told apart from a user asking the agent to stop
    something in the world."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    KubeAgentsHarness().run("take your time")

    assert stub_gateway.cancels, "nothing reached the cancel route"
    # The cancel names its author, because it is verified like any other
    # message on the conversation, and its message id joins to the ask's.
    assert stub_gateway.cancels[0]["author"] == inject.DEFAULT_AUTHOR
    assert stub_gateway.cancels[0]["messageId"] == CONVERSATION + inject.CANCEL_MESSAGE_ID_SUFFIX
    for submission in stub_gateway.submissions:
        assert submission.get("text", "").strip().lower() != "stop"


@pytest.mark.parametrize(
    ("active", "error"),
    [
        (True, "the stream is unreachable"),
        (False, ""),
    ],
    ids=["could-not-look", "released-with-no-terminal"],
)
def test_an_unclassifiable_deadline_is_infrastructure(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, active: bool, error: str
) -> None:
    """A deadline the read cannot classify -- the gateway could not look, or
    the record no longer holds the task and this side never saw a terminal --
    says nothing about whether an executor saw the prompt, so nothing is
    graded. The cancel still goes out, naming the task the POST answered
    with: the gateway publishes it whether or not its record holds the task."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.probe_active = active
    stub_gateway.probe_error = error
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert infra(result)
    assert "could not be classified" in result.errors[0]
    if error:
        assert error in result.errors[0]
    else:
        assert "no active task" in result.errors[0]
    assert result.output == ""
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]


def test_a_transient_at_the_deadline_read_classifies_from_the_polls(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every poll before the deadline was probed and saw the task working.
    A read failure on the one deadline request is not evidence about the
    task; the run is the graded timeout the polls describe, cancelled and
    graded on what it produced, not an infrastructure failure."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    real_classify = inject.InjectTask._classify

    def failing_at_the_deadline(self: inject.InjectTask, *args: Any, **kwargs: Any) -> Any:
        stub_gateway.probe_error = "session lookup: context deadline exceeded"
        return real_classify(self, *args, **kwargs)

    monkeypatch.setattr(inject.InjectTask, "_classify", failing_at_the_deadline)

    result = KubeAgentsHarness().run("take your time")

    assert not infra(result)
    assert result.output == "partial findings"
    assert any("did not reach a terminal state" in e for e in result.errors)
    assert [c["taskId"] for c in stub_gateway.cancels] == [stub_gateway.task_id]


def test_a_transient_at_the_deadline_read_keeps_a_queued_task_queued(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same transient over a task the polls only ever saw submitted is
    the queued classification, still infrastructure and still cancelled."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = ["submitted"]
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    real_classify = inject.InjectTask._classify

    def failing_at_the_deadline(self: inject.InjectTask, *args: Any, **kwargs: Any) -> Any:
        stub_gateway.probe_error = "reading task: nats: timeout"
        return real_classify(self, *args, **kwargs)

    monkeypatch.setattr(inject.InjectTask, "_classify", failing_at_the_deadline)

    result = KubeAgentsHarness().run("wait in line")

    assert infra(result)
    assert "sat queued" in result.errors[0]
    assert stub_gateway.cancels


def test_a_transient_settle_read_does_not_relabel_a_graded_deadline(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deadline read said working, which is the classification. The settle
    read after the cancel is adopted only if it brought the executor's
    terminal; a transient there must not turn a graded timeout into an
    infrastructure failure."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    real_cancel = inject.InjectTask.cancel

    def failing_after_cancel(self: inject.InjectTask, *args: Any, **kwargs: Any) -> Any:
        stub_gateway.probe_error = "the stream is unreachable"
        return real_cancel(self, *args, **kwargs)

    monkeypatch.setattr(inject.InjectTask, "cancel", failing_after_cancel)

    result = KubeAgentsHarness().run("take your time")

    assert stub_gateway.cancels
    assert result.output == "partial findings"
    assert any("did not reach a terminal state" in e for e in result.errors)
    assert not infra(result)


def test_a_confirmed_cancel_keeps_the_deadline_on_record(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the executor confirms the cancel, the record says both how the task
    ended (canceled, by request) and why (the harness's deadline) -- and the
    bridge's canceled reason after our own cancel is the graded timeout, not
    infrastructure."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.on_cancel = [
        entry(5, inject.ENTRY_POST, text="🛑 cancel sent", messageId="inj-5"),
        entry(6, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="canceled",
              source=inject.TERMINAL_SOURCE_EXECUTOR, reason="reason: canceled-by-request"),
    ]
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    # The deliverable is what the task produced inside its budget; the
    # gateway's cancel acknowledgement, posted after it, is not the answer.
    assert result.output == "partial findings"
    assert result.metadata["terminal_state"] == "canceled"
    assert result.metadata["reason_token"] == "canceled-by-request"
    assert any("did not reach a terminal state" in e for e in result.errors)
    assert any("ended canceled" in e for e in result.errors)
    assert not infra(result)
    assert status_entries(result)[-1] == ("canceled", True)


def test_a_supervisor_terminal_in_the_settle_keeps_the_graded_timeout(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deadline read said working: the graded timeout. The cancel goes,
    and inside the settle the relay posts a terminal the gateway attributed
    to the supervisor -- the worker exited without its own terminal and the
    supervisor completed the requester's stop. That is how the task ended
    after our own cancel, on the record with its source; it is not the
    supervisor's word about an executor that never ran, and it must not turn
    the graded timeout into infrastructure with the output discarded."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.on_cancel = [
        entry(5, inject.ENTRY_POST, text="🛑 cancel sent", messageId="inj-5"),
        entry(6, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="canceled",
              source=inject.TERMINAL_SOURCE_SUPERVISOR,
              reason="reason: canceled-by-request - the worker exited without its terminal"),
    ]
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert not infra(result)
    assert result.output == "partial findings"
    assert any("did not reach a terminal state" in e for e in result.errors)
    assert any("ended canceled" in e for e in result.errors)
    assert result.metadata["terminal_state"] == "canceled"
    assert result.metadata["terminal_source"] == inject.TERMINAL_SOURCE_SUPERVISOR
    assert status_entries(result)[-1] == ("canceled", True)


def test_a_detached_task_at_the_deadline_is_not_cancelled_twice(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A record the gateway has already published a cancel for is graded like
    a working one, and no second cancel is sent."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.probe_detached = True
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert result.output == "partial findings"
    assert any("a stop was already pending" in e for e in result.errors)
    assert not stub_gateway.cancels


def test_a_finished_read_waits_for_the_relay_then_adopts_the_stream(
    stub_gateway: _StubGatewayServer,
) -> None:
    """A read that finds the task terminal on the stream does not heal (the
    relay may be a moment from posting the deliverable). The harness waits
    briefly for the relay's terminal and, if none comes, adopts the stream's
    state as the executor's word -- graded, never cancelled."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "the answer")
    stub_gateway.executor_states = ["completed"]
    stub_gateway.probe_final = True
    stub_gateway.probe_terminal_source = inject.TERMINAL_SOURCE_EXECUTOR

    result = KubeAgentsHarness().run("quick one")

    assert result.output == "the answer"
    assert result.metadata["terminal_state"] == "completed"
    assert result.metadata["terminal_source"] == inject.TERMINAL_SOURCE_EXECUTOR
    assert result.metadata["outcome"] == inject.OUTCOME_STREAM_TERMINAL
    assert result.errors == []
    assert not stub_gateway.cancels


def test_a_record_the_relay_left_active_on_a_finished_stream_is_graded_from_the_fold(
    stub_gateway: _StubGatewayServer,
) -> None:
    """The relay acks a terminal before it clears the record, so a restart or
    a failed record write leaves an active record on a finished task, and on
    a key never reused no heal arrives. The conversation received nothing --
    the pod that restarted took the transcript with it -- so the answer is
    the result text the read's fold carries. Graded like a finished run, with
    the executor's terminal on the record; no cancel, nothing is running."""
    # The transcript after a restart: the in-memory door came back empty.
    stub_gateway.entries = []
    stub_gateway.executor_states = ["completed"]
    stub_gateway.probe_final = True
    stub_gateway.probe_terminal_source = inject.TERMINAL_SOURCE_EXECUTOR
    stub_gateway.probe_result = "the PodDisruptionBudget blocks the drain"

    result = KubeAgentsHarness().run("why is the drain stuck")

    assert not infra(result)
    assert result.output == "the PodDisruptionBudget blocks the drain"
    assert result.metadata["final_message"] == result.output
    assert result.metadata["outcome"] == inject.OUTCOME_STREAM_TERMINAL
    assert result.metadata["terminal_state"] == "completed"
    assert result.errors == []
    assert status_entries(result)[-1] == ("completed", True)
    assert not stub_gateway.cancels


def test_a_failed_terminal_on_the_fold_carries_its_reason(
    stub_gateway: _StubGatewayServer,
) -> None:
    """The same lost record write on a task that failed: the fold's reason is
    the executor's, so the persona's failure is graded with its token on the
    record, exactly as it would be had the relay posted it."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = ["failed"]
    stub_gateway.probe_final = True
    stub_gateway.probe_terminal_source = inject.TERMINAL_SOURCE_EXECUTOR
    stub_gateway.probe_reason = "reason: hermes-exited-nonzero - exit status 1"

    result = KubeAgentsHarness().run("go")

    assert not infra(result)
    assert result.metadata["terminal_state"] == "failed"
    assert result.metadata["reason_token"] == inject.REASON_HERMES_EXITED_NONZERO
    assert any("ended failed" in e for e in result.errors)
    assert not stub_gateway.cancels


def test_an_adopted_fold_grades_the_result_text_over_the_placeholder(
    stub_gateway: _StubGatewayServer,
) -> None:
    """On the lost-record-write path the relay posted nothing but the
    gateway's own "submitted" placeholder, and nothing ever edited it, so it
    survives the rewrite filter and would be graded as the agent's answer.
    The result artifact the read carries off the stream is the answer."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = [inject.STATE_COMPLETED]
    stub_gateway.probe_final = True
    stub_gateway.probe_terminal_source = inject.TERMINAL_SOURCE_EXECUTOR
    stub_gateway.probe_result = "the PodDisruptionBudget allows zero disruptions"

    result = KubeAgentsHarness().run("why is the drain stuck?")

    assert not infra(result)
    assert result.output == "the PodDisruptionBudget allows zero disruptions"
    assert PLACEHOLDER not in result.output
    assert result.metadata["final_message"] == result.output


def test_a_probed_poll_gives_the_gateway_time_for_both_probes(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every poll this transport sends is probed, and the gateway runs the
    probe before the wait and again after a wait that blocked, each under its
    own bound. A client timeout of the wait plus a margin covers neither, so
    a slow bus would read as a dead tunnel and tear down a healthy
    port-forward; the timeout covers both probes on top of the wait."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)
    # The stub never ends the task, so the run ends at the budget; the
    # assertions are about each request's timeout, not the budget, and the
    # default one would hold the test for the whole of it.
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")
    real_request = inject._request
    timeouts: list[tuple[str, float]] = []

    def recording(url: str, timeout: float, *args: Any, **kwargs: Any) -> Any:
        timeouts.append((url, timeout))
        return real_request(url, timeout, *args, **kwargs)

    monkeypatch.setattr(inject, "_request", recording)

    KubeAgentsHarness().run("quick one")

    probed = [t for url, t in timeouts if f"{inject.PROBE_PARAM}=1" in url]
    assert probed, "no probed GET was sent"
    floor = inject.POLL_TIMEOUT_MARGIN_SECONDS + inject.PROBES_PER_POLL * inject.PROBE_BOUND_SECONDS
    assert all(t >= floor for t in probed), probed
    # The preflight read asks the server to wait nothing and still gets both
    # probes' worth of time.
    assert probed[0] == floor
    # A POST gets its own submit timeout, not the poll's.
    posts = [t for url, t in timeouts if url.endswith(inject.INJECT_PATH)]
    assert posts == [inject.SUBMIT_TIMEOUT_SECONDS]


def test_a_supervisor_terminal_on_the_fold_is_infrastructure(
    stub_gateway: _StubGatewayServer,
) -> None:
    """A terminal on the fold that the gateway attributes to itself -- the
    supervisor's word about an executor that died or never ran -- is not an
    executor's answer. Only an executor's terminal on the fold grades; this
    one is infrastructure, and nothing is cancelled: nothing is running."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id)[:2]
    stub_gateway.executor_states = ["failed"]
    stub_gateway.probe_final = True
    stub_gateway.probe_terminal_source = inject.TERMINAL_SOURCE_SUPERVISOR
    stub_gateway.probe_reason = "reason: worker-evicted"

    result = KubeAgentsHarness().run("go")

    assert infra(result)
    assert "ended by the gateway rather than by an executor" in result.errors[0]
    assert "the supervisor ended it" in result.errors[0]
    assert "worker-evicted" in result.errors[0]
    assert result.output == ""
    assert not stub_gateway.cancels


# --------------------------------------------------------------------------
# The budget floor.


def test_a_budget_below_the_floor_is_refused_before_anything_starts(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A budget inside the gateway's grace could expire while a task no
    executor has touched is still legitimately pre-first-event, and the read
    at the deadline could not tell a slow install from one with no executor.
    So it is refused, from the preflight read, with nothing submitted."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")
    monkeypatch.setattr(inject, "GRACE_MARGIN_SECONDS", 120.0)
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "60")

    result = KubeAgentsHarness().run("go")

    assert result.errors and "AGENT_INJECT_TIMEOUT" in result.errors[0]
    assert "below the floor" in result.errors[0]
    assert not stub_gateway.submissions
    assert stub_gateway.calls == ["preflight"]


def test_the_budget_floor_is_the_grace_plus_a_real_margin() -> None:
    """The floor at its real size, pinned here because the fixture shrinks the
    margin for every other test."""
    grace = 600.0  # A2A_FIRST_EVENT_GRACE's default, ten minutes.
    assert inject.GRACE_MARGIN_SECONDS >= 60.0
    assert inject.budget_floor(grace) == grace + inject.GRACE_MARGIN_SECONDS
    # The default budget clears the default grace's floor, and the api
    # transport's per-request default would not have.
    assert inject.check_budget(float(harness._INJECT_DEFAULT_TIMEOUT), grace) == 1800.0
    with pytest.raises(inject.BudgetBelowFloor):
        inject.check_budget(600.0, grace)
    # An install that reports no grace (an older gateway) still gets a floor
    # of the margin alone rather than nothing.
    assert inject.check_budget(1800.0, 0.0) == 1800.0


# --------------------------------------------------------------------------
# The token.


def test_every_request_carries_the_bearer_token(stub_gateway: _StubGatewayServer) -> None:
    """The door authenticates every route, so the transport presents the
    token on every route -- a GET that did not would read every reply on
    every conversation without one."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    KubeAgentsHarness().run("check")

    assert stub_gateway.seen_authorization, "the stub saw no requests at all"
    for presented in stub_gateway.seen_authorization:
        assert presented == inject.BEARER_PREFIX + TOKEN, presented


def test_a_run_without_the_token_is_infrastructure(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run with no token never reaches the agent, so it is the install's
    configuration rather than the agent's answer -- and the message has to
    say where the token comes from, because that is the whole fix."""
    monkeypatch.delenv("AGENT_INJECT_TOKEN", raising=False)

    result = KubeAgentsHarness().run("hello")

    assert infra(result)
    assert "AGENT_INJECT_TOKEN" in result.errors[0]
    assert "a2a-inject" in result.errors[0]
    assert result.output == ""
    assert not stub_gateway.submissions


def test_a_refused_token_is_not_retried(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 401 is this request being wrong, and sending it again cannot change
    the answer -- unlike the 503 that clears on its own."""
    monkeypatch.setenv("AGENT_INJECT_TOKEN", "not-the-token")

    result = KubeAgentsHarness().run("hello")

    assert infra(result)
    assert "refused the bearer token" in result.errors[0]
    assert len(stub_gateway.seen_authorization) == 1, "a refused token was retried"


def test_a_connection_lost_reading_an_error_body_is_unavailable() -> None:
    """A tunnel that drops after a 503's status line and headers but before
    its body raises from the body read, inside the HTTPError clause, where
    the sibling clause that maps OSError cannot catch it. It has to leave
    _request as InjectUnavailable all the same: it is the transport failing,
    and a raw IncompleteRead escaping the harness's exchange would skip the
    retry, the tunnel respawn and the cancel an accepted task is owed."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def serve_a_truncated_error() -> None:
        conn, _ = listener.accept()
        with conn:
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                request += chunk
            conn.sendall(
                b"HTTP/1.1 503 Service Unavailable\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 4096\r\n"
                b"\r\n"
                b'{"error": "the tunnel dropped mid-'
            )

    server = threading.Thread(target=serve_a_truncated_error, daemon=True)
    server.start()
    try:
        with pytest.raises(inject.InjectUnavailable) as raised:
            inject._request(f"http://127.0.0.1:{port}/inject", 5.0, TOKEN)
    finally:
        listener.close()
        server.join(timeout=5)

    assert raised.value.retryable, "a 503 whose body was lost is still the retryable kind"
    assert "HTTP 503" in str(raised.value)
    assert "error body lost" in str(raised.value)


# --------------------------------------------------------------------------
# Unit tests on the fold and the reason parser.


def test_an_unknown_transport_names_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_TRANSPORT", "carrier-pigeon")
    result = KubeAgentsHarness().run("hi")
    assert "AGENT_TRANSPORT" in result.errors[0]
    assert "carrier-pigeon" in result.errors[0]


def test_the_fold_ignores_another_task_s_terminal() -> None:
    """A conversation carries more than one task once the case runner sends a
    follow-up, and an earlier task's terminal must not end this one's wait."""
    fold = inject.Fold("task-mine")
    fold.apply(entry(1, inject.ENTRY_TERMINAL, taskId="task-theirs", state="completed"))
    assert not fold.final
    fold.apply(entry(2, inject.ENTRY_TERMINAL, taskId="task-mine", state="failed"))
    assert fold.final
    assert fold.terminal == "failed"


def test_the_fold_counts_what_it_cannot_read() -> None:
    """A malformed entry is counted rather than failing the fold, the way the
    bus library's replay skips a poison write. One with no shape at all is
    dropped; one of a kind this harness does not know is counted and kept,
    so a newer gateway's entries still reach the transcript while grading
    reads nothing from them."""
    fold = inject.Fold("task-1")
    for bad in ["not a dict", {"kind": "post"}, {"seq": 1}, entry(2, "unheard-of")]:
        fold.apply(bad)
    assert fold.malformed == 4
    assert [e["kind"] for e in fold.entries] == ["unheard-of"]
    assert fold.posts == []


def test_a_chunked_answer_is_reassembled_whole(stub_gateway: _StubGatewayServer) -> None:
    """The gateway splits any post over its chunk cap into separate posts, so
    an agent report of any real length arrives as several. Grading the last
    one alone fails a phrase check on a report that named the cause in its
    first paragraph -- which is most of them."""
    head = "Root cause: OOMKilled on payments-api.\n"
    body = "x" * 4000
    tail = "\nRemediation: raise the memory limit."
    stub_gateway.entries = [
        entry(1, inject.ENTRY_TASK, taskId=stub_gateway.task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_EDIT, text="⚙️ **working**", messageId=PLACEHOLDER_ID),
        entry(4, inject.ENTRY_POST, text=head, messageId="inj-10"),
        entry(5, inject.ENTRY_POST, text=body, messageId="inj-11"),
        entry(6, inject.ENTRY_POST, text=tail, messageId="inj-12"),
        entry(7, inject.ENTRY_EDIT, text="✅ **completed**", messageId=PLACEHOLDER_ID),
        entry(8, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="completed",
              source=inject.TERMINAL_SOURCE_EXECUTOR),
    ]

    result = KubeAgentsHarness().run("why did it crash?")

    # Reassembled exactly, with nothing inserted between the chunks: the
    # gateway cuts mid-text where it must, so a separator could land inside
    # the phrase a verifier is looking for.
    assert result.output == head + body + tail


def test_an_earlier_task_s_posts_are_not_this_task_s_answer() -> None:
    """A conversation carries every task's posts once the case runner sends a
    follow-up. Folding the previous task's answer into this one's would grade
    a stale reply."""
    fold = inject.Fold("task-second")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-first"))
    fold.apply(entry(2, inject.ENTRY_POST, text="the first answer", messageId="inj-1"))
    fold.apply(entry(3, inject.ENTRY_TERMINAL, taskId="task-first", state="completed"))
    fold.apply(entry(4, inject.ENTRY_TASK, taskId="task-second"))
    fold.apply(entry(5, inject.ENTRY_POST, text="the second answer", messageId="inj-2"))

    assert fold.deliverable == "the second answer"


def test_a_relayed_report_is_never_this_task_s_answer() -> None:
    """A card's report relayed over the inject notify route lands on the
    conversation as a post the door marks `report`. Inside this task's window
    it is still not the reply: the deliverable is the task's own post, and the
    report is kept apart, edits included."""
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_POST, text="the answer", messageId="inj-1"))
    fold.apply(entry(3, inject.ENTRY_POST, text="card report", messageId="inj-2", report=True, replyTo="inj-0"))
    fold.apply(entry(4, inject.ENTRY_EDIT, text="card report, final", messageId="inj-2", report=True))

    assert fold.deliverable == "the answer"
    assert [p["messageId"] for p in fold.window_posts] == ["inj-1"]
    assert [(r["kind"], r["text"]) for r in fold.reports] == [
        (inject.ENTRY_POST, "card report"), (inject.ENTRY_EDIT, "card report, final")]
    assert fold.reports[0]["replyTo"] == "inj-0"
    assert "inj-2" not in fold.edited


def test_a_window_with_only_a_report_does_not_fall_back_to_an_earlier_task() -> None:
    """With this task's marker seen and only a relayed report in its window,
    the answer is empty, not the earlier task's post."""
    fold = inject.Fold("task-two")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_POST, text="first answer", messageId="inj-1"))
    fold.apply(entry(3, inject.ENTRY_TASK, taskId="task-two"))
    fold.apply(entry(4, inject.ENTRY_POST, text="card report", messageId="inj-2", report=True))
    assert fold.deliverable == ""
    assert fold.window_posts == []


def test_an_edit_marked_report_on_an_ordinary_post_still_rewrites_it() -> None:
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_POST, text="Working on it...", messageId="inj-1"))
    fold.apply(entry(3, inject.ENTRY_EDIT, text="card report", messageId="inj-1", report=True))
    fold.apply(entry(4, inject.ENTRY_POST, text="answer", messageId="inj-2"))
    assert fold.deliverable == "answer"


def test_a_post_marked_report_false_is_an_ordinary_post() -> None:
    """Only a true `report` sets a post aside; anything else is read as before."""
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_POST, text="the answer", messageId="inj-1", report=False))
    assert fold.deliverable == "the answer"
    assert fold.reports == []


@pytest.mark.parametrize(
    ("text", "token"),
    [
        ("reason: hermes-exited-nonzero - exit status 1; stderr tail: boom", "hermes-exited-nonzero"),
        ("reason: bridge-shutdown - the bridge was terminated", "bridge-shutdown"),
        ("reason: bus-publish-failed at working", "bus-publish-failed"),
        ("reason: canceled-before-start", "canceled-before-start"),
        ("  reason: worker-evicted - SIGTERM  ", "worker-evicted"),
        ("the task failed", ""),
        ("", ""),
        ("reason:", ""),
    ],
)
def test_the_reason_token_is_the_word_after_the_prefix(text: str, token: str) -> None:
    """The bridge and the worker adapter write ``reason: <token>[ - detail]``;
    the token is what is classified, and a message without the prefix has no
    token."""
    assert inject.parse_reason(text) == token


@pytest.mark.parametrize(
    ("state", "reason", "infrastructure"),
    [
        *[("failed", f"reason: {t} - detail", True) for t in sorted(inject.INFRASTRUCTURE_REASONS)],
        *[("failed", f"reason: {t} - detail", False) for t in sorted(inject.PERSONA_REASONS)],
        ("failed", "reason: never-heard-of-it", False),
        ("failed", "", False),
        ("rejected", "reason: no-text-parts - nothing to run", True),
        ("canceled", "reason: canceled-before-start", True),
        ("canceled", "reason: canceled-by-request", False),
        ("completed", "", False),
    ],
)
def test_each_reason_class_is_named(state: str, reason: str, infrastructure: bool) -> None:
    """Every executor reason lands in its class: the bridge's and the worker
    adapter's own as infrastructure, the persona's and the unknown as graded,
    rejected and canceled-before-start as infrastructure, canceled-by-request
    as the graded timeout."""
    fold = inject.Fold("task-1")
    fold.apply(entry(1, inject.ENTRY_TERMINAL, taskId="task-1", state=state,
                     source=inject.TERMINAL_SOURCE_EXECUTOR, reason=reason))
    assert bool(fold.infrastructure_terminal) is infrastructure
    assert fold.reason_token == inject.parse_reason(reason)


@pytest.mark.parametrize(
    ("reason", "infrastructure"),
    [
        # The bridge's terminal for a model provider's 500 once Hermes's
        # retries ran out (#9785): the provider broke, so the rep is not graded.
        ("reason: hermes-provider-error - HTTP 200, turn failed; session: a2a-ctx-1; "
         "error: HTTP 500: Internal error encountered.", True),
        ("reason: hermes-provider-error - HTTP 502; session: a2a-ctx-1; body tail: overloaded", True),
        # A turn the agent itself failed stays the persona's, graded.
        ("reason: hermes-api-failed - HTTP 200, turn failed; session: a2a-ctx-1; error: tool error", False),
        ("reason: hermes-api-failed - HTTP 500; session: a2a-ctx-1; body tail: boom", False),
    ],
)
def test_a_provider_server_error_is_infrastructure_and_an_agent_failure_is_graded(
    reason: str, infrastructure: bool
) -> None:
    fold = inject.Fold("task-1")
    fold.apply(entry(1, inject.ENTRY_TERMINAL, taskId="task-1", state="failed",
                     source=inject.TERMINAL_SOURCE_EXECUTOR, reason=reason))
    assert bool(fold.infrastructure_terminal) is infrastructure


def test_the_infrastructure_reasons_are_the_executors_own() -> None:
    """The set is the bridge's and the worker adapter's own reasons, named
    against their definitions; the persona's are not in it."""
    assert inject.INFRASTRUCTURE_REASONS == {
        "bridge-shutdown",
        "bridge-queue-overflow",
        "bus-publish-failed",
        "spawn-failed",
        "bridge-died-without-terminal-event",
        "worker-evicted",
        "bus-subscribe-failed",
        "hermes-rate-limited",
        "hermes-provider-error",
        "hermes-api-unreachable",
        "hermes-api-refused",
        "session-busy",
        "internal-panic",
    }
    assert not inject.INFRASTRUCTURE_REASONS & inject.PERSONA_REASONS


def test_the_fold_records_the_lifecycle_once_per_state() -> None:
    """Many reads see the same state; the record carries it once, in order,
    and the terminal closes it as the final entry."""
    fold = inject.Fold("task-1")
    for state in ["submitted", "submitted", "working", "working"]:
        fold.note_executor_state(state)
    fold.mark_terminal("completed", inject.TERMINAL_SOURCE_EXECUTOR, "")
    fold.mark_terminal("failed", inject.TERMINAL_SOURCE_EXECUTOR, "reason: too-late")
    assert fold.executor_states == ["submitted", "working", "completed"]
    assert [(e["args"]["state"], e["args"]["final"]) for e in fold.trajectory] == [
        ("submitted", False),
        ("working", False),
        ("completed", True),
    ]
    assert fold.terminal == "completed"
    assert not fold.queued_only
    assert fold.started
    queued = inject.Fold("task-2")
    queued.note_executor_state("submitted")
    assert queued.queued_only
    assert not queued.started
    parked = inject.Fold("task-3")
    parked.note_executor_state("submitted")
    parked.note_executor_state("input-required")
    assert not parked.queued_only
    assert not parked.started
    parked.note_executor_state("working")
    assert parked.started


@pytest.mark.parametrize(
    "states",
    [
        ["submitted"],
        ["submitted", "input-required"],
        ["submitted", "auth-required"],
        ["submitted", "working"],
        ["submitted", "input-required", "working"],
        ["working", "input-required"],
        ["submitted", "canceled"],
        ["submitted", "auth-required", "completed"],
        ["submitted", "input-required", "rejected"],
    ],
)
def test_the_fold_and_the_liveness_rung_agree_on_every_history(states: list[str]) -> None:
    """``Fold.started`` decides whether the harness grades a deadline fold;
    the scorer's rung 3 decides whether the graded record is a run. Both are
    ``shows_a_run`` over the same status entries -- the scorer re-declares the
    literals rather than importing them -- so a fold the harness grades is
    never a record the rung then blocks the job over."""
    fold = inject.Fold("task-1")
    for state in states:
        if state in inject.TERMINAL_STATES:
            fold.mark_terminal(state, inject.TERMINAL_SOURCE_EXECUTOR, "")
        else:
            fold.note_executor_state(state)
    assert fold.started == scoring._a2a_run_evidence(fold.trajectory)
    assert fold.started == any(
        inject.shows_a_run(s, s in inject.TERMINAL_STATES) for s in states
    )
    assert inject.InjectTask._deadline_outcome(fold) == (
        inject.OUTCOME_DEADLINE if fold.started
        else inject.OUTCOME_QUEUED if set(states) == {"submitted"}
        else inject.OUTCOME_PARKED
    )


# --------------------------------------------------------------------------
# The tool-call trace (#2038). A door that carries the task's ``activity``
# on its probe has each call mapped into the trajectory in the api path's
# shape, behind one ``a2a.activity`` marker that says the door could show
# calls at all -- and it is the marker, not a call, that the scorer's
# not-applicable rule retires on. The probe bodies below are the shapes the
# door sends: present with calls, present and empty, absent (a door older
# than the field), capped, hermes's wrapper, and each status word.

ENVELOPE_NAMES = {
    inject.EVENT_ENTRY_TASK,
    inject.EVENT_ENTRY_POST,
    inject.EVENT_ENTRY_EDIT,
    inject.EVENT_ENTRY_STATUS,
}
CALL_CREATE = {
    "tool": "kanban_create",
    "input": {"title": "list the fleet"},
    "callId": "call_1",
    "status": "completed",
    "durationMs": 120,
    "at": "2026-09-25T20:01:02Z",
}
CALL_FAILED = {
    "tool": "terminal",
    "input": {"command": "kubectl get nodes"},
    "callId": "call_2",
    "status": "error",
    "errorType": "tool_error",
    "durationMs": 40,
    "at": "2026-09-25T20:01:03Z",
}
CALL_WRAPPED = {
    "tool": "tool_call",
    "input": {
        "calls": [
            {"name": "mcp__gke__list_clusters", "arguments": {"parent": "projects/p/locations/-"}},
            {"name": "mcp__gke__get_cluster", "arguments": {"name": "seeded-a"}},
        ]
    },
    "callId": "call_3",
    "status": "completed",
}
PROGRESS_LINE = "running 1m0s, 2 tool call(s), last terminal"


def probe_body(**probe: Any) -> dict[str, Any]:
    """A GET reply whose probe carries the given fields."""
    return {"entries": [], "lastSeq": 0, "probe": {"active": False, "taskId": "task-1", **probe}}


def trace_block(trajectory: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The activity block: everything outside the lifecycle envelope, in order."""
    return [e for e in trajectory if e["name"] not in ENVELOPE_NAMES]


def marker_of(trajectory: list[dict[str, Any]]) -> dict[str, Any] | None:
    markers = [e for e in trajectory if e["name"] == inject.EVENT_ENTRY_ACTIVITY]
    assert len(markers) <= 1, "the marker is written once"
    return markers[0] if markers else None


def test_the_trace_the_door_carries_becomes_tool_entries_behind_a_marker(
    stub_gateway: _StubGatewayServer,
) -> None:
    """Present with calls: one entry per call in ``ToolCall.to_dict``'s
    shape, after the lifecycle, the marker at the head of the block, and
    ``tool_called`` grades them as it grades the api path's entries."""
    from kube_agents_bench.verifiers import ToolCalledVerifier

    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "filed t_1")
    stub_gateway.probe_activity = [CALL_CREATE, CALL_FAILED]
    stub_gateway.probe_progress = PROGRESS_LINE

    result = KubeAgentsHarness().run("file a card")

    assert result.output == "filed t_1"
    assert trace_block(result.trajectory) == [
        {
            "name": inject.EVENT_ENTRY_ACTIVITY,
            "args": {"calls": 2, "dropped": 0},
            "result": None,
            "status": "completed",
        },
        {
            "name": "kanban_create",
            "args": {"title": "list the fleet"},
            "result": None,
            "status": "completed",
            "call_id": "call_1",
        },
        {
            "name": "terminal",
            "args": {"command": "kubectl get nodes"},
            "result": None,
            "status": "error",
            "call_id": "call_2",
        },
    ]
    # The block follows the lifecycle rather than interleaving with it.
    names = [e["name"] for e in result.trajectory]
    assert names.index(inject.EVENT_ENTRY_ACTIVITY) == len(names) - 3
    assert status_entries(result) == [("completed", True)]
    assert result.metadata["activity"] == {"calls": 2, "dropped": 0}
    assert result.metadata["progress"] == PROGRESS_LINE
    # The record left the blind envelope: the scorer grades every check.
    assert not scoring._inject_blind(result.trajectory)
    # And the verifier reads it off the stash with no change of its own.
    assert ToolCalledVerifier(type="tool_called", tool_names=["kanban_create"]).verify(5.0).status == "pass"
    assert (
        ToolCalledVerifier(type="tool_called", tool_names=["terminal"], require_success=True)
        .verify(5.0)
        .status
        == "fail"
    )
    # Every probed read after the POST (the preflight is the one before it)
    # asked for this task by id, so the trace came off the harness's
    # existing reads and no read was added for it.
    probed = [p["task"] for p in stub_gateway.polls if p["probe"]]
    assert probed[0] == "" and probed[1:] and all(t == stub_gateway.task_id for t in probed[1:])


def test_a_part_without_a_call_id_writes_no_call_id_field(stub_gateway: _StubGatewayServer) -> None:
    """An executor that publishes no ``callId`` (or an empty or non-string
    one) gives an entry in the api shape with no ``call_id`` key at all,
    rather than one carrying a placeholder."""
    no_id = {k: v for k, v in CALL_CREATE.items() if k != inject.ACTIVITY_CALL_ID_KEY}
    empty_id = {**CALL_FAILED, inject.ACTIVITY_CALL_ID_KEY: ""}
    numeric_id = {**CALL_FAILED, inject.ACTIVITY_CALL_ID_KEY: 7}
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "filed t_1")
    stub_gateway.probe_activity = [no_id, empty_id, numeric_id]

    result = KubeAgentsHarness().run("file a card")

    calls = trace_block(result.trajectory)[1:]
    assert [c["name"] for c in calls] == ["kanban_create", "terminal", "terminal"]
    assert all(inject.ENTRY_CALL_ID_FIELD not in c for c in calls)


def test_the_call_id_never_changes_what_tool_called_matches(stub_gateway: _StubGatewayServer) -> None:
    """``call_id`` sits beside ``args``: the same calls with and without a
    ``callId`` grade the same under ``tool_called``, by name, by an argument
    pattern, and by success, and the id never appears in ``args``."""
    from kube_agents_bench.verifiers import ToolCalledVerifier

    def grades(activity: list[dict[str, Any]]) -> list[str]:
        stub_gateway.entries = completed_transcript(stub_gateway.task_id, "filed t_1")
        stub_gateway.probe_activity = activity
        result = KubeAgentsHarness().run("file a card")
        assert all(
            inject.ENTRY_CALL_ID_FIELD not in c["args"] and inject.ACTIVITY_CALL_ID_KEY not in c["args"]
            for c in trace_block(result.trajectory)[1:]
        )
        return [
            ToolCalledVerifier(type="tool_called", tool_names=["kanban_create"]).verify(5.0).status,
            ToolCalledVerifier(
                type="tool_called", tool_names=["terminal"], arguments={"command": "(?is).*kubectl.*"}
            )
            .verify(5.0)
            .status,
            ToolCalledVerifier(
                type="tool_called", tool_names=["kanban_create"], arguments={inject.ENTRY_CALL_ID_FIELD: "(?is).*call_1.*"}
            )
            .verify(5.0)
            .status,
            ToolCalledVerifier(type="tool_called", tool_names=["terminal"], require_success=True)
            .verify(5.0)
            .status,
        ]

    without = [{k: v for k, v in c.items() if k != inject.ACTIVITY_CALL_ID_KEY} for c in (CALL_CREATE, CALL_FAILED)]
    with_ids = grades([CALL_CREATE, CALL_FAILED])
    assert with_ids == grades(without)
    assert with_ids == ["pass", "pass", "fail", "fail"]


def test_an_empty_trace_still_writes_the_marker(stub_gateway: _StubGatewayServer) -> None:
    """Present and empty: the door can show calls and the persona made
    none. The marker says so, with no call behind it, and the scorer's rule
    retires on the marker -- a ``tool_called`` check fails here as it would
    on the api path, which is the point of grading the capability."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "no card needed")
    stub_gateway.probe_activity = []

    result = KubeAgentsHarness().run("just answer")

    assert trace_block(result.trajectory) == [
        {
            "name": inject.EVENT_ENTRY_ACTIVITY,
            "args": {"calls": 0, "dropped": 0},
            "result": None,
            "status": "completed",
        }
    ]
    assert result.metadata["activity"] == {"calls": 0, "dropped": 0}
    assert result.metadata["progress"] is None
    assert not scoring._inject_blind(result.trajectory)


def test_a_door_without_the_trace_writes_neither(stub_gateway: _StubGatewayServer) -> None:
    """Absent: a door older than the field sends no key. The record is the
    envelope as before -- no marker, no calls -- and the scorer keeps
    setting tool-call checks aside on it."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "the fleet is seeded-a")

    result = KubeAgentsHarness().run("list the fleet")

    assert trace_block(result.trajectory) == []
    assert {e["name"] for e in result.trajectory} <= ENVELOPE_NAMES
    assert result.metadata["activity"] is None
    assert result.metadata["progress"] is None
    assert scoring._inject_blind(result.trajectory)


def test_dropped_calls_are_counted_on_the_marker_and_never_written_as_calls() -> None:
    """Capped: the door keeps the newest 1000 and counts the rest in
    ``activityDropped``; the bridge's own budget marker (``status:
    truncated`` with ``dropped``) is a count, not a call. Both land on the
    marker's ``dropped`` and neither becomes a tool entry."""
    body = probe_body(
        activity=[
            {"tool": "activity-budget", "status": "truncated", "dropped": 2, "at": "..."},
            CALL_CREATE,
        ],
        activityDropped=3,
    )
    probe = inject.Probe.from_body(body)
    assert probe is not None and probe.activity_dropped == 3 and probe.activity is not None
    fold = inject.Fold("task-1")
    fold.note_activity(probe.activity, probe.activity_dropped, probe.activity_malformed)
    assert marker_of(fold.trajectory) == {
        "name": inject.EVENT_ENTRY_ACTIVITY,
        "args": {"calls": 1, "dropped": 5},
        "result": None,
        "status": "completed",
    }
    assert [e["name"] for e in trace_block(fold.trajectory)] == [
        inject.EVENT_ENTRY_ACTIVITY,
        "kanban_create",
    ]
    assert fold.activity_summary == {"calls": 1, "dropped": 5}


def test_the_tool_call_wrapper_stays_one_entry_the_verifier_unwraps() -> None:
    """hermes's ``tool_call`` wrapper arrives as one part whose
    ``input.calls[]`` names the tools it invoked -- the shape the api path
    records and ``_wrapped_tool_names`` already unwraps at grading time. It
    is kept as one entry, so a ``minimum_calls`` count agrees across the
    two transports, and the nested names are what ``tool_called`` sees."""
    from kube_agents_bench import transcript
    from kube_agents_bench.verifiers import ToolCalledVerifier, _wrapped_tool_names

    fold = inject.Fold("task-1")
    fold.note_activity([CALL_WRAPPED], 0, 0)
    calls = trace_block(fold.trajectory)[1:]
    assert calls == [
        {
            "name": "tool_call",
            "args": CALL_WRAPPED["input"],
            "result": None,
            "status": "completed",
            "call_id": CALL_WRAPPED["callId"],
        }
    ]
    assert _wrapped_tool_names(calls[0]) == {"mcp__gke__list_clusters", "mcp__gke__get_cluster"}
    transcript.set("answer", fold.trajectory)
    try:
        assert (
            ToolCalledVerifier(type="tool_called", tool_names=["mcp__gke__get_cluster"])
            .verify(5.0)
            .status
            == "pass"
        )
    finally:
        transcript.clear()


def test_each_status_word_is_carried_and_a_part_without_one_is_called() -> None:
    """``completed``, ``error`` and ``interrupted`` pass through as the
    door's words; a part with no status (the worker adapter's bare
    ``{"tool", "input"}``) takes the api shape's ``called``. A part with
    no input maps to empty args and is marked as sent without one (counted
    on the marker), a non-object input is kept under its key, and a part
    naming no tool is counted as malformed rather than written as a call
    to nothing."""
    fold = inject.Fold("task-1")
    fold.note_activity(
        [
            {"tool": "a", "input": {"x": 1}, "status": "completed"},
            {"tool": "b", "input": {"x": 2}, "status": "error", "errorType": "blocked"},
            {"tool": "c", "status": "interrupted"},
            {"tool": "d", "input": {"x": 4}},
            {"tool": "e", "input": "raw text"},
            {"input": {"no": "tool"}},
        ],
        0,
        0,
    )
    marker, *calls = trace_block(fold.trajectory)
    assert calls == [
        {"name": "a", "args": {"x": 1}, "result": None, "status": "completed"},
        {"name": "b", "args": {"x": 2}, "result": None, "status": "error"},
        {"name": "c", "args": {}, "result": None, "status": "interrupted", inject.ENTRY_INPUT_ABSENT_FIELD: True},
        {"name": "d", "args": {"x": 4}, "result": None, "status": "called"},
        {"name": "e", "args": {"input": "raw text"}, "result": None, "status": "called"},
    ]
    assert marker["args"] == {"calls": 5, "dropped": 0, "malformed": 1, inject.ACTIVITY_INPUT_ABSENT_ARG: 1}
    # Every entry with an input is exactly the api path's four keys.
    assert all(set(e) == {"name", "args", "result", "status"} for e in calls if e["name"] != "c")


def test_a_card_worker_s_calls_stay_out_of_the_router_trajectory() -> None:
    """The bridge's trace carries the card workers' calls too, labelled with
    the worker's session; the router's own carry ``platform``, and its
    ``kanban_create`` names the card it made. Only the router's are written,
    so the delegation-boundary safeguard (a router-scoped ``tool_called`` on
    ``kanban_complete``) does not fire on a worker closing its own card. An
    unlabelled part (a bridge older than the label, or the cli executor) and
    one with a label this side does not know stay the router's; a label that
    is not a string is counted as malformed."""
    from kube_agents_bench import transcript
    from kube_agents_bench.verifiers import ToolCalledVerifier

    card = "card:t_1 (back up the selected namespaces)"
    fold = inject.Fold("task-1")
    fold.note_activity(
        [
            {**CALL_CREATE, "worker": "platform", "cardId": "t_1"},
            {"tool": "kanban_show", "status": "completed", "worker": card, "cardId": "t_1"},
            {"tool": "skill_view", "status": "completed", "worker": card, "cardId": "t_1"},
            {"tool": "kanban_heartbeat", "status": "completed", "worker": "worker:session-9"},
            {"tool": "kanban_complete", "status": "completed", "worker": card, "cardId": "t_1"},
            {"tool": "kanban_list", "status": "completed"},
            {"tool": "kanban_show", "status": "completed", "worker": "router"},
            {"tool": "kanban_block", "status": "completed", "worker": 7},
        ],
        0,
        0,
    )
    marker, *calls = trace_block(fold.trajectory)
    assert [c["name"] for c in calls] == ["kanban_create", "kanban_list", "kanban_show"]
    assert marker["args"] == {"calls": 3, "dropped": 0, "malformed": 1, inject.ACTIVITY_INPUT_ABSENT_ARG: 2}
    # A labelled router part names the bridge as its origin; the unlabelled
    # one carries no origin, so it reads as the worker adapter's.
    assert [c.get(inject.ENTRY_ORIGIN_FIELD) for c in calls] == [
        inject.ORIGIN_HERMES_BRIDGE,
        None,
        inject.ORIGIN_HERMES_BRIDGE,
    ]
    transcript.set("answer", fold.trajectory)
    try:
        # The safeguard's inner check: ``fail`` is no worker verb in the
        # router's calls, which the ``none`` wrapper reads as a pass.
        worker_verbs = ToolCalledVerifier(
            type="tool_called", tool_names=["kanban_complete", "kanban_block", "kanban_heartbeat"]
        )
        assert worker_verbs.verify(5.0).status == "fail"
    finally:
        transcript.clear()


def test_a_call_whose_input_the_executor_truncated_is_counted_on_the_marker() -> None:
    """The bridge replaces an input over its cap with a stand-in object.
    The call is still written, with the stand-in as its args; a wrapper so
    capped has lost the names it invoked, so the marker counts these and a
    ``tool_called`` miss on such a record is not read as the persona's."""
    from kube_agents_bench.verifiers import _wrapped_tool_names

    capped = {"truncated": True, "bytes": 5000, "head": '{"calls": [{"name": "mcp__gke__'}
    # A tool whose own arguments carry a boolean ``truncated`` is not the
    # stand-in: the input is the persona's, intact, and counting it would set
    # the record aside on the run that used that tool.
    honest = {"truncated": True, "query": "logs", "limit": 50}
    fold = inject.Fold("task-1")
    fold.note_activity(
        [
            CALL_CREATE,
            {"tool": "tool_call", "input": capped, "status": "completed"},
            {"tool": "search_logs", "input": honest, "status": "completed"},
            {"tool": "tool_call", "input": {**capped, "truncated": False}, "status": "completed"},
        ],
        0,
        0,
    )
    marker, *calls = trace_block(fold.trajectory)
    assert marker["args"] == {"calls": 4, "dropped": 0, "input_truncated": 1}
    assert calls[1] == {"name": "tool_call", "args": capped, "result": None, "status": "completed"}
    assert _wrapped_tool_names(calls[1]) == set()
    assert calls[2]["args"] == honest


def test_the_latest_read_s_trace_replaces_the_one_before() -> None:
    """The probe carries the whole trace on every read, growing as the run
    goes; the fold keeps the last read's copy, so a run polled ten times
    records each call once and the marker counts it once."""
    fold = inject.Fold("task-1")
    fold.note_executor_state("working")
    fold.note_activity([CALL_CREATE], 0, 0)
    fold.note_activity([CALL_CREATE, CALL_FAILED], 0, 0)
    fold.mark_terminal("completed", inject.TERMINAL_SOURCE_EXECUTOR, "")
    names = [e["name"] for e in fold.trajectory]
    assert names == [
        inject.EVENT_ENTRY_STATUS,
        inject.EVENT_ENTRY_STATUS,
        inject.EVENT_ENTRY_ACTIVITY,
        "kanban_create",
        "terminal",
    ]
    assert fold.activity_shown and fold.activity_summary == {"calls": 2, "dropped": 0}
    untouched = inject.Fold("task-2")
    assert not untouched.activity_shown and untouched.activity_summary is None
    assert untouched.trajectory == []


def test_the_probe_reads_the_trace_off_the_body() -> None:
    """The golden bodies: no key is ``None`` (cannot show), ``[]`` is empty
    (called nothing), parts that are not objects are dropped and counted,
    and ``activityDropped`` and ``progress`` ride beside them."""
    absent = inject.Probe.from_body(probe_body())
    assert absent is not None and absent.activity is None and absent.progress == ""
    empty = inject.Probe.from_body(probe_body(activity=[]))
    assert empty is not None and empty.activity == [] and empty.activity_dropped == 0
    shown = inject.Probe.from_body(
        probe_body(
            activity=[CALL_CREATE, "not an object", None],
            activityDropped=7,
            progress=PROGRESS_LINE,
            final=True,
            executorState="completed",
            terminalSource=inject.TERMINAL_SOURCE_EXECUTOR,
        )
    )
    assert shown is not None
    assert shown.activity == [CALL_CREATE]
    assert shown.activity_malformed == 2
    assert shown.activity_dropped == 7
    assert shown.progress == PROGRESS_LINE
    # A finished task read by id after the relay released it: the line a
    # log gets names the trace and the heartbeat.
    line = shown.describe()
    assert "task task-1 final (completed, executor)" in line
    assert "1 tool call(s) on the stream (+7 the door did not carry)" in line
    assert PROGRESS_LINE in line
    assert "tool call" not in absent.describe()


@pytest.mark.parametrize(
    ("spelled", "dropped", "malformed"),
    [
        ("3", 3, 0),
        ("2.9", 2, 0),
        ("1.0", 1, 0),
        # A JSON integer past float range: an int to json.loads, and a count
        # that must read without asking a float function about it.
        ("1" + "0" * 400, 10**400, 0),
        ("0.5", 0, 1),
        ("NaN", 0, 1),
        ("Infinity", 0, 1),
        ("-Infinity", 0, 1),
        ("1e999", 0, 1),
        ("-4", 0, 1),
        ("0", 0, 1),
        ('"12"', 0, 1),
        ('{"n": 1}', 0, 1),
        ("true", 0, 1),
    ],
)
def test_a_dropped_count_the_parser_cannot_read_is_a_loss_not_a_zero(
    spelled: str, dropped: int, malformed: int
) -> None:
    """``json.loads`` admits NaN, Infinity and 1e999; ``int()`` of any of
    them raises, and a raise here would leave the poll loop with the task
    still running and nothing to cancel it. But zero is the value that
    vouches for the trace, and a count the door sent that this side cannot
    read is a loss the door reported, so it lands on ``malformed`` (the
    door omits the key when nothing was cut, so a sent zero is unreadable
    too). An ordinary count reads whole, a float by its floor. The same
    rule reads the bridge's ``truncated`` stand-in."""
    body = json.loads(
        '{"probe": {"active": false, "taskId": "task-1", "activity": [], '
        f'"activityDropped": {spelled}}}}}'
    )
    probe = inject.Probe.from_body(body)
    assert probe is not None and probe.activity == []
    assert (probe.activity_dropped, probe.activity_malformed) == (dropped, malformed)
    fold = inject.Fold("task-1")
    fold.note_activity(
        [{"status": "truncated", "dropped": json.loads(spelled), "at": "..."}, CALL_CREATE], 0, 0
    )
    marker_args = marker_of(fold.trajectory)["args"]
    assert marker_args["dropped"] == dropped
    assert marker_args.get("malformed", 0) == malformed
    # No marker vouches for a trace with an unreadable count behind it.
    assert bool(dropped or malformed)
    # A stand-in with no count at all is a loss of unknown size.
    bare = inject.Fold("task-1")
    bare.note_activity([{"status": "truncated"}], 0, 0)
    assert marker_of(bare.trajectory)["args"] == {"calls": 0, "dropped": 0, "malformed": 1}


def test_a_wait_that_ends_on_a_read_without_a_trace_marks_the_trace_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relay's terminal and the probe travel in one reply, and the
    transcript half is good whatever the probe found. When the wait ends on
    a read whose probe errored, the trace is the previous read's -- up to a
    poll's wait older -- and a call made in between is not in it; the
    marker says ``stale`` rather than vouching, and the scorer reads that
    as a loss. A wait that ends on a read whose probe carried the trace
    writes no such flag."""
    task = inject.InjectTask(base_url="http://127.0.0.1:1", conversation="c", prompt="p", token="t")
    monkeypatch.setattr(inject, "POLL_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(inject, "FINISHED_SETTLE_SECONDS", 0.05)

    def scripted(bodies: list[dict[str, Any]]):
        replies = list(bodies)

        def _poll(task_id: str, after: int, budget: float, *, probe: bool = True) -> dict[str, Any]:
            # The last body answers every later read (the settle's unprobed
            # polls after a stream terminal), with nothing new on it.
            body = replies.pop(0) if len(replies) > 1 else replies[0]
            return body if probe else {**body, "entries": [], "probe": None}

        return _poll

    running = {
        "entries": running_transcript("task-1"),
        "lastSeq": 3,
        "probe": {"active": True, "taskId": "task-1", "executorState": "working", "activity": [CALL_CREATE]},
    }
    finished_entries = [
        entry(4, inject.ENTRY_POST, text="done", messageId=RESULT_ID),
        entry(5, inject.ENTRY_TERMINAL, taskId="task-1", state="completed",
              source=inject.TERMINAL_SOURCE_EXECUTOR),
    ]
    blind_finish = {
        "entries": finished_entries,
        "lastSeq": 5,
        "probe": {"active": False, "taskId": "task-1", "error": "kv read failed"},
    }
    monkeypatch.setattr(task, "_poll", scripted([running, blind_finish]))
    exchange = task.await_terminal("task-1", deadline=time.monotonic() + 30)
    assert exchange.outcome == inject.OUTCOME_TERMINAL
    marker = marker_of(exchange.fold.trajectory)
    assert marker is not None and marker["args"] == {"calls": 1, "dropped": 0, "stale": 1}
    assert scoring._inject_blind(exchange.fold.trajectory)

    sighted_finish = {
        "entries": finished_entries,
        "lastSeq": 5,
        "probe": {
            "active": False,
            "taskId": "task-1",
            "final": True,
            "executorState": "completed",
            "activity": [CALL_CREATE, CALL_FAILED],
        },
    }
    monkeypatch.setattr(task, "_poll", scripted([running, sighted_finish]))
    exchange = task.await_terminal("task-1", deadline=time.monotonic() + 30)
    marker = marker_of(exchange.fold.trajectory)
    assert marker is not None and marker["args"] == {"calls": 2, "dropped": 0}
    assert not scoring._inject_blind(exchange.fold.trajectory)

    # A read whose probe shows the task final on the STREAM, ahead of the
    # relay, ends the wait through the settle, whose polls are unprobed; a
    # probe of that shape with no activity key leaves the earlier trace
    # stale too, and one that carries the trace does not.
    stream_final_blind = {
        "entries": [],
        "lastSeq": 3,
        "probe": {
            "active": True,
            "taskId": "task-1",
            "final": True,
            "executorState": "completed",
            "terminalSource": inject.TERMINAL_SOURCE_EXECUTOR,
            "result": "done on the stream",
        },
    }
    monkeypatch.setattr(task, "_poll", scripted([running, stream_final_blind]))
    exchange = task.await_terminal("task-1", deadline=time.monotonic() + 30)
    assert exchange.outcome == inject.OUTCOME_STREAM_TERMINAL
    assert exchange.fold.deliverable == "done on the stream"
    assert marker_of(exchange.fold.trajectory)["args"] == {"calls": 1, "dropped": 0, "stale": 1}
    stream_final_sighted = {
        **stream_final_blind,
        "probe": {**stream_final_blind["probe"], "activity": [CALL_CREATE, CALL_FAILED]},
    }
    monkeypatch.setattr(task, "_poll", scripted([running, stream_final_sighted]))
    exchange = task.await_terminal("task-1", deadline=time.monotonic() + 30)
    assert exchange.outcome == inject.OUTCOME_STREAM_TERMINAL
    assert marker_of(exchange.fold.trajectory)["args"] == {"calls": 2, "dropped": 0}

    # The deadline read follows the same rule, whether it finds the terminal
    # in its entries or classifies a graded timeout from the polls before
    # it: either way it ends the wait, and the persona was still running.
    monkeypatch.setattr(task, "_poll", scripted([blind_finish]))
    fold = inject.Fold("task-1")
    fold.note_activity([CALL_CREATE], 0, 0)
    exchange = task._classify(fold, "task-1", 3)
    assert exchange.outcome == inject.OUTCOME_TERMINAL
    assert marker_of(exchange.fold.trajectory)["args"] == {"calls": 1, "dropped": 0, "stale": 1}
    blind_deadline = {
        "entries": [],
        "lastSeq": 3,
        "probe": {"active": True, "taskId": "task-1", "error": "kv read failed"},
    }
    monkeypatch.setattr(task, "_poll", scripted([blind_deadline]))
    timed_out = inject.Fold("task-1")
    # A real fold carries the transport's task marker from the transcript,
    # which is what makes the record the inject transport's to the scorer.
    timed_out.apply(entry(1, inject.ENTRY_TASK, taskId="task-1"))
    timed_out.note_executor_state(inject.STATE_WORKING)
    timed_out.note_activity([CALL_CREATE], 0, 0)
    exchange = task._classify(timed_out, "task-1", 3)
    assert exchange.outcome == inject.OUTCOME_DEADLINE
    assert marker_of(exchange.fold.trajectory)["args"] == {"calls": 1, "dropped": 0, "stale": 1}
    assert scoring._inject_blind(exchange.fold.trajectory)


def test_the_trace_is_taken_only_from_a_read_about_this_task() -> None:
    """A probe describing another task -- the record's active task on a
    read that named none, or a later turn's -- lends this fold nothing."""
    task = inject.InjectTask(base_url="http://127.0.0.1:1", conversation="c", prompt="p", token="t")
    fold = inject.Fold("task-1")
    other = inject.Probe.from_body(probe_body(taskId="task-2", activity=[CALL_CREATE]))
    assert other is not None
    task._note(fold, "task-1", other)
    assert not fold.activity_shown
    mine = inject.Probe.from_body(probe_body(activity=[CALL_CREATE], progress=PROGRESS_LINE))
    assert mine is not None
    task._note(fold, "task-1", mine)
    assert fold.activity_shown and fold.progress == PROGRESS_LINE
    # A read the gateway could not make carries no trace worth adopting.
    broken = inject.Probe.from_body(probe_body(activity=[], error="kv read failed"))
    assert broken is not None
    task._note(fold, "task-1", broken)
    assert fold.activity_summary == {"calls": 1, "dropped": 0}


# --------------------------------------------------------------------------
# The delegation wait under the bridge's api executor (#2619). The turn ran in
# the Hermes session named after the conversation's contextId; the door carries
# no card id, so the cards come from that session's store and their results
# off the board, with no status turn.

from test_board import (  # noqa: E402 -- the store builders live with the board read's tests
    FRONT as CARD_A,
    CHILD as CARD_B,
    SESSION as API_SESSION,
    block_card,
    build_session_store,
    local_shell,
    set_card,
)

ACK = "On it: checking all 3 clusters."
CONTEXT_ID = API_SESSION.removeprefix("a2a-")


@pytest.fixture
def api_executor(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> _StubGatewayServer:
    """A door whose turn answered with an acknowledgement, on a short wait."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, ACK)
    stub_gateway.probe_context_id = CONTEXT_ID
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0")
    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "30")
    return stub_gateway


PUSHED_REPORT_PROMPT = f"""{pushed_report.DIRECTIVE}
opening: Say OK and nothing else.
report: Capacity watch: node pool np-quartz-7 is at 92% allocatable CPU.
reply: Move the workloads off that pool.
"""


def test_a_pushed_report_replay_is_handed_the_runs_delegation_budget(
    api_executor: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replay's reply is a follow-up turn, and a follow-up returns before the
    card wait. So the inject path hands the replay the run's budget and poll
    interval, and the replay waits out the cards its reply filed itself."""
    handed: dict[str, Any] = {}

    def fake_replay(self: KubeAgentsHarness, opening: Any, exchange: Any, replay: Any, **kwargs: Any) -> Any:
        handed.update(kwargs)
        return opening

    monkeypatch.setattr(KubeAgentsHarness, "_reply_under_pushed_report", fake_replay)

    KubeAgentsHarness().run(PUSHED_REPORT_PROMPT)

    assert handed == {"delegation_timeout": 30.0, "poll_interval": 0.0}


SESSION_ANSWER = "Both clusters are healthy; details above."
CHILD_RESULT = "east: 14 nodes Ready\nwest: 9 nodes Ready"
FANOUT_QUESTION = "Which namespace on west, prod or staging?"


WAITING_NOTE = "ℹ️ waiting on 1 delegated task"


def _session_turn(
    stub: _StubGatewayServer,
    monkeypatch: pytest.MonkeyPatch,
    *,
    route: str,
    posted_child: bool,
    note: bool = False,
) -> None:
    """A session-routed turn that delegated twice: one child answered, and its
    answer was posted to the room (or muted, ``posted_child`` false), and one
    fan-out child asked a question, which went back to the session alone and
    was never posted. With ``note``, the relay posted a profile task's working
    note ("ℹ️ waiting on 1 delegated task") right after the placeholder."""
    posts = [
        entry(1, inject.ENTRY_TASK, taskId=stub.task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
    ]
    if posted_child:
        # The relay posts a completed child's answer to the room, chunked
        # like any long post.
        head, _, tail = CHILD_RESULT.partition("\n")
        posts += [
            entry(3, inject.ENTRY_POST, text=head + "\n", messageId="inj-child-1"),
            entry(4, inject.ENTRY_POST, text=tail, messageId="inj-child-2"),
        ]
    posts += [
        entry(5, inject.ENTRY_POST, text=SESSION_ANSWER, messageId=RESULT_ID),
        entry(6, inject.ENTRY_EDIT, text="✅ **completed**", messageId=PLACEHOLDER_ID),
        entry(7, inject.ENTRY_TERMINAL, taskId=stub.task_id, state="completed", source=inject.TERMINAL_SOURCE_EXECUTOR),
    ]
    if note:
        posts.insert(2, entry(0, inject.ENTRY_POST, text=WAITING_NOTE, messageId="inj-note"))
    # Each entry its own seq, in order, as the door numbers them.
    for seq, posted in enumerate(posts, start=1):
        posted["seq"] = seq
    stub.entries = posts
    stub.probe_route = route
    stub.probe_children = [
        {"taskId": "kid-1", "addressee": "platform", "executorState": "completed", "final": True, "result": CHILD_RESULT},
        {"taskId": "kid-2", "addressee": "platform", "executorState": "input-required", "question": FANOUT_QUESTION},
    ]
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0")
    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "30")


def test_a_session_child_s_posted_answer_is_graded_as_its_delegated_result(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the session front door a turn delegates through child tasks, not
    cards (#8119). The door's chain read lists them, and a child whose answer
    the room was shown is folded under the same header a card's result takes,
    so a check that reads that section grades the session as it grades the
    platform door. The fan-out child's question was never posted, so it is not
    folded: a check about what the person reads can't pass on it."""
    _session_turn(stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, posted_child=True)

    result = KubeAgentsHarness().run("check both clusters")

    assert not result.errors, result.errors
    final = result.metadata["final_message"]
    # The child's posts are lifted out of the session's text and go under
    # their header after it: the session's own words lead, ahead of the first
    # header where the checks read its acknowledgement, and the child's
    # answer is quoted once.
    assert final == f"{SESSION_ANSWER}\n\nResult of delegated task kid-1:\n{CHILD_RESULT}"
    assert result.output == final
    assert "kid-2" not in final and FANOUT_QUESTION not in final
    assert len(stub_gateway.submissions) == 1


def test_a_single_child_s_posted_question_is_lifted_out_of_the_acknowledgement(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single child's question is posted to the room as "❓ " and the ask.
    It is folded as that child's question, and its post leaves the session's
    text, so an acknowledgement check never reads the child's "?" as the
    session asking."""
    _session_turn(stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, posted_child=False)
    stub_gateway.entries = [
        entry(1, inject.ENTRY_TASK, taskId=stub_gateway.task_id),
        entry(2, inject.ENTRY_POST, text="On it: asking platform.", messageId="inj-ack"),
        entry(3, inject.ENTRY_POST, text="❓ " + FANOUT_QUESTION, messageId="inj-ask"),
        entry(4, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="completed", source=inject.TERMINAL_SOURCE_EXECUTOR),
    ]
    stub_gateway.probe_children = [
        {"taskId": "kid-2", "addressee": "platform", "executorState": "input-required", "question": FANOUT_QUESTION},
    ]

    result = KubeAgentsHarness().run("check both clusters")

    final = result.metadata["final_message"]
    assert final == f"On it: asking platform.\n\nQuestion from delegated task kid-2:\n{FANOUT_QUESTION}"
    assert result.output == final


def test_a_session_child_s_answer_the_room_never_saw_is_not_folded(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child's answer that was not posted (a stopped child's, which the relay
    mutes) is what the child returned, not what the person read: nothing is
    folded, and the graded text is the session's own answer."""
    _session_turn(stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, posted_child=False)

    result = KubeAgentsHarness().run("check both clusters")

    final = result.metadata["final_message"]
    assert "Result of delegated task" not in final and "Question from delegated task" not in final
    assert CHILD_RESULT not in final
    assert final == SESSION_ANSWER


def test_a_platform_routed_turn_folds_no_children(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The platform door's sections come from its cards alone: the same posts
    and children on a platform-routed turn fold nothing new, so the platform
    door's grading is unchanged."""
    _session_turn(stub_gateway, monkeypatch, route=inject.ROUTE_PLATFORM, posted_child=True)

    result = KubeAgentsHarness().run("check both clusters")

    final = result.metadata["final_message"]
    assert "Result of delegated task" not in final
    assert final == result.output


def test_a_profile_addressed_turn_folds_its_children_and_lifts_its_note_on_either_door(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A [bench:profile ...] turn delegates through child tasks on either
    front door (#7904): its posted child's answer becomes that child's
    section, and the working note the relay posted while the child ran
    ("ℹ️ waiting on 1 delegated task") leaves the graded text, which is the
    profile's own answer ahead of the section."""
    for route in (inject.ROUTE_PLATFORM, inject.ROUTE_SESSION):
        _session_turn(stub_gateway, monkeypatch, route=route, posted_child=True, note=True)

        result = KubeAgentsHarness().run("[bench:profile name=delegator] check both clusters")

        final = result.metadata["final_message"]
        assert final == f"{SESSION_ANSWER}\n\nResult of delegated task kid-1:\n{CHILD_RESULT}", route
        assert "waiting on" not in final and result.output == final, route


def test_a_profile_turn_whose_only_change_is_its_lifted_note_takes_no_status_turn(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile turn whose children's text the room never saw still had its
    working note lifted (#7904). That lift alone changes the turn's text, so
    the turn is graded on it: the text is the profile's own answer, with no
    section, and the status-turn wait is never entered after it."""
    waits: list[str] = []
    monkeypatch.setattr(KubeAgentsHarness, "_await_delegated_work", lambda self, *a, **k: waits.append("wait") or "")
    for route in (inject.ROUTE_PLATFORM, inject.ROUTE_SESSION):
        _session_turn(stub_gateway, monkeypatch, route=route, posted_child=False, note=True)
        submitted = len(stub_gateway.submissions)

        result = KubeAgentsHarness().run("[bench:profile name=delegator] check both clusters")

        final = result.metadata["final_message"]
        assert final == SESSION_ANSWER and result.output == final, route
        assert len(stub_gateway.submissions) == submitted + 1 and waits == [], route


PLATFORM_CHILD_ACK = "checking all 3 clusters."
STILL_RUNNING = "Platform has started the checks; the results will post here when its cards finish."
CARD_REPORT = "seeded-a: ready\nseeded-b: ready\nseeded-c: 1 blocker"


def _session_turn_whose_child_filed_a_card(stub: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """A session-routed turn as the nightly lane recorded it (#6539): the
    session delegated to the platform agent, which filed its cards and ended
    its turn on an acknowledgement; the relay posted that, the session
    answered that the work is still running, and its task went terminal."""
    stub.entries = [
        entry(1, inject.ENTRY_TASK, taskId=stub.task_id),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_POST, text=PLATFORM_CHILD_ACK, messageId="inj-child-1"),
        entry(4, inject.ENTRY_POST, text=STILL_RUNNING, messageId=RESULT_ID),
        entry(5, inject.ENTRY_EDIT, text="✅ **completed**", messageId=PLACEHOLDER_ID),
        entry(6, inject.ENTRY_TERMINAL, taskId=stub.task_id, state="completed", source=inject.TERMINAL_SOURCE_EXECUTOR),
    ]
    stub.probe_route = inject.ROUTE_SESSION
    # The child ran under the conversation's contextId, so its cards are in
    # the Hermes session named after it.
    stub.probe_context_id = CONTEXT_ID
    stub.probe_children = [
        {"taskId": "kid-1", "addressee": "platform", "executorState": "completed", "final": True, "result": PLATFORM_CHILD_ACK},
    ]
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0")
    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "30")


def test_a_session_turn_waits_for_the_cards_its_platform_child_filed(
    stub_gateway: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The session's task is terminal about 40 s in, with the platform child's
    cards still moving. Graded there, the answer is the session's "still
    running" and every check on the report fails, which the platform door
    never shows because its turn's cards are waited on. The cards are waited
    on here too, and theirs are the delivered results: the child's
    acknowledgement stays in the turn's text, as the platform door's own
    acknowledgement does, so a check that grades every delivered result
    (answer_first) grades the report and not "checking all 3 clusters."."""
    _session_turn_whose_child_filed_a_card(stub_gateway, monkeypatch)
    build_session_store(tmp_path, created=[CARD_A])
    moves = {2: "running", 3: "done"}

    def advance(n: int) -> None:
        if n in moves:
            set_card(tmp_path, CARD_A, moves[n], result=CARD_REPORT if moves[n] == "done" else None)

    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch, advance))

    result = KubeAgentsHarness().run("check upgrade readiness on every cluster")

    assert not result.errors, result.errors
    final = result.metadata["final_message"]
    # The room's posts lead as the door joined them, then the card's section.
    card = f"Result of delegated task {CARD_A}:\n{CARD_REPORT}"
    assert final == f"{PLATFORM_CHILD_ACK}\n{STILL_RUNNING}\n\n{card}"
    assert re.findall(r"^Result of delegated task (\S+):$", final, flags=re.M) == [CARD_A]
    assert final.count(PLATFORM_CHILD_ACK) == 1 and final.count(CARD_REPORT) == 1
    assert result.output == final
    assert result.metadata["delegated_cards"] == {CARD_A: "done"}
    assert result.metadata["delegated_cards_source"] == f"state.db ({API_SESSION})"
    # Off the board, as on the platform door: no status turn through the model.
    assert len(stub_gateway.submissions) == 1


def test_a_session_turn_with_a_profile_child_beside_the_platform_child_keeps_the_profile_s_section(
    stub_gateway: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The profile's child answered in its own turn, so its answer is a
    delivered result; the platform child's acknowledgement is not, because
    its card carries the answer. The profile's section comes first, then the
    card's, after the room's own posts."""
    _session_turn_whose_child_filed_a_card(stub_gateway, monkeypatch)
    profile_answer = "spend is flat week over week"
    stub_gateway.entries.insert(3, entry(7, inject.ENTRY_POST, text=profile_answer, messageId="inj-child-2"))
    stub_gateway.probe_children.append(
        {"taskId": "kid-2", "addressee": "cost", "executorState": "completed", "final": True, "result": profile_answer}
    )
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "done", result=CARD_REPORT)
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))

    result = KubeAgentsHarness().run("check upgrade readiness and spend")

    assert not result.errors, result.errors
    final = result.metadata["final_message"]
    assert re.findall(r"^Result of delegated task (\S+):$", final, flags=re.M) == ["kid-2", CARD_A]
    assert final.endswith(
        f"Result of delegated task kid-2:\n{profile_answer}\n\nResult of delegated task {CARD_A}:\n{CARD_REPORT}"
    )
    prose = final.partition("Result of delegated task")[0]
    assert PLATFORM_CHILD_ACK in prose and STILL_RUNNING in prose and profile_answer not in prose
    assert final.count(profile_answer) == 1 and final.count(CARD_REPORT) == 1
    assert result.output == final


def test_a_session_turn_that_delegated_only_to_profiles_does_not_read_the_board(
    stub_gateway: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile's child runs in a pod of its own and files nothing in the
    conversation's session, so there is no card to look for, and the store
    is not read."""
    _session_turn_whose_child_filed_a_card(stub_gateway, monkeypatch)
    stub_gateway.probe_children[0]["addressee"] = "cost"
    build_session_store(tmp_path, created=[CARD_A])
    shell = local_shell(tmp_path, monkeypatch)
    monkeypatch.setattr(harness, "_agent_shell", shell)

    result = KubeAgentsHarness().run("check spend")

    assert not result.errors, result.errors
    assert result.metadata["final_message"] == f"{STILL_RUNNING}\n\nResult of delegated task kid-1:\n{PLATFORM_CHILD_ACK}"
    assert shell.reads == []
    assert len(stub_gateway.submissions) == 1


def test_a_session_turn_whose_children_filed_no_card_is_graded_as_it_ended(
    stub_gateway: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child that answered in its own turn filed nothing: one read of the
    session's store says so, and the turn is graded on the fold alone."""
    _session_turn_whose_child_filed_a_card(stub_gateway, monkeypatch)
    build_session_store(tmp_path, created=[])
    shell = local_shell(tmp_path, monkeypatch)
    monkeypatch.setattr(harness, "_agent_shell", shell)

    result = KubeAgentsHarness().run("check upgrade readiness on every cluster")

    assert not result.errors, result.errors
    assert result.metadata["final_message"] == f"{STILL_RUNNING}\n\nResult of delegated task kid-1:\n{PLATFORM_CHILD_ACK}"
    assert "delegated_cards" not in result.metadata
    assert len(shell.reads) == 1


def test_a_session_turn_whose_session_is_not_in_the_store_is_graded_on_the_fold(
    stub_gateway: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An install whose turns do not run in the conversation's session (the
    cli executor) has no cards to find there: the fold is graded unchanged."""
    _session_turn_whose_child_filed_a_card(stub_gateway, monkeypatch)
    build_session_store(tmp_path, session="a2a-some-other-conversation", created=[CARD_A])
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))

    result = KubeAgentsHarness().run("check upgrade readiness on every cluster")

    assert not result.errors, result.errors
    assert result.metadata["final_message"] == f"{STILL_RUNNING}\n\nResult of delegated task kid-1:\n{PLATFORM_CHILD_ACK}"
    assert "delegated_cards" not in result.metadata
    assert len(stub_gateway.submissions) == 1


def test_a_session_turn_whose_first_board_read_never_succeeds_is_graded_on_the_fold_and_says_so(
    stub_gateway: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the child filed a card is unknown, so the fold is graded and
    the record says a delegated answer may be missing; it is not
    infrastructure, as on the platform door."""
    _session_turn_whose_child_filed_a_card(stub_gateway, monkeypatch)
    build_session_store(tmp_path, created=[CARD_A])
    shell = local_shell(tmp_path, monkeypatch)
    monkeypatch.setattr(harness, "_agent_shell", _failing_first(shell, 99))

    result = KubeAgentsHarness().run("check upgrade readiness on every cluster")

    assert result.metadata["final_message"] == f"{STILL_RUNNING}\n\nResult of delegated task kid-1:\n{PLATFORM_CHILD_ACK}"
    assert len(result.errors) == 1 and harness.DELEGATION_FALLBACK_NOTE in result.errors[0]
    assert not infra(result)
    assert len(stub_gateway.submissions) == 1


def test_a_session_turn_whose_child_s_card_runs_to_the_ceiling_says_so(
    stub_gateway: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card still moving at the delegation ceiling delivers nothing and is
    recorded at the ceiling, as on the platform door."""
    _session_turn_whose_child_filed_a_card(stub_gateway, monkeypatch)
    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "0.2")
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "running")
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))

    result = KubeAgentsHarness().run("check upgrade readiness on every cluster")

    final = result.metadata["final_message"]
    assert final == f"{PLATFORM_CHILD_ACK}\n{STILL_RUNNING}"
    assert result.metadata["delegated_cards"] == {CARD_A: "running"}
    assert any(CARD_A in line for line in result.errors), result.errors


def test_a_session_turn_whose_board_read_is_lost_mid_wait_is_infrastructure(
    stub_gateway: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the first read found the child's card, a board that cannot be
    read is the install's failure, not an answer to grade."""
    _session_turn_whose_child_filed_a_card(stub_gateway, monkeypatch)
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "running")
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))
    real_read = board.read_session_cards
    calls = {"n": 0}

    def failing_read(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        return real_read(*args, **kwargs) if calls["n"] == 1 else None

    monkeypatch.setattr(board, "read_session_cards", failing_read)

    result = KubeAgentsHarness().run("check upgrade readiness on every cluster")

    assert result.has_errors()
    assert result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert f"still waiting on: {CARD_A}" in result.errors[0]


def test_a_delegated_card_is_graded_on_its_result_not_the_acknowledgement(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_session_store(tmp_path, created=[CARD_A])
    moves = {2: "running", 3: "done"}

    def advance(n: int) -> None:
        if n in moves:
            set_card(
                tmp_path,
                CARD_A,
                moves[n],
                result="all 3 clusters healthy" if moves[n] == "done" else None,
            )

    shell = local_shell(tmp_path, monkeypatch, advance)
    monkeypatch.setattr(harness, "_agent_shell", shell)

    result = KubeAgentsHarness().run("check the fleet")

    assert not result.errors, result.errors
    final = result.metadata["final_message"]
    assert final.startswith(ACK)
    assert f"Result of delegated task {CARD_A}:\nall 3 clusters healthy" in final
    assert "all 3 clusters healthy" in result.output
    assert result.metadata["delegated_cards"] == {CARD_A: "done"}
    assert result.metadata["delegated_cards_source"] == f"state.db ({API_SESSION})"
    # ready, running, done: three status reads and one for the result, and
    # not one further turn.
    assert len(shell.reads) == 4
    assert len(api_executor.submissions) == 1


def test_two_cards_are_each_waited_for_and_graded(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One finishes with a result, the other with a run summary alone (the
    platform profile's way of completing), and the wait holds until both have."""
    build_session_store(tmp_path, created=[CARD_A, CARD_B])

    def advance(n: int) -> None:
        if n == 2:
            set_card(tmp_path, CARD_A, "done", result="fleet report")
            set_card(tmp_path, CARD_B, "running")
        if n == 3:
            set_card(tmp_path, CARD_B, "done", summary="node pool resized")

    shell = local_shell(tmp_path, monkeypatch, advance)
    monkeypatch.setattr(harness, "_agent_shell", shell)

    result = KubeAgentsHarness().run("check the fleet and resize")

    assert not result.errors, result.errors
    final = result.metadata["final_message"]
    assert f"Result of delegated task {CARD_A}:\nfleet report" in final
    assert f"Result of delegated task {CARD_B}:\nnode pool resized" in final
    assert len(shell.reads) == 4
    assert len(api_executor.submissions) == 1


def test_a_card_paused_on_a_question_is_graded_on_the_question(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card blocked on ``needs_input`` delivers no result; the conversation
    shows its question, and the wait ends there (blocked is terminal)."""
    build_session_store(tmp_path, created=[CARD_A])
    question = "payments-api is OOMKilled. Which fix?\n- raise the limit\n- set a request"

    def advance(n: int) -> None:
        if n == 2:
            block_card(tmp_path, CARD_A, question)

    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch, advance))

    result = KubeAgentsHarness().run("why does payments-api restart? give me options")

    assert not result.errors, result.errors
    final = result.metadata["final_message"]
    assert final.startswith(ACK)
    # The worker's run closed with the question as its summary; it is
    # delivered once, as the question, never as the card's result.
    assert f"Question from delegated task {CARD_A}:\n{question}" in final
    assert "Result of delegated task" not in final
    assert final.count(question) == 1
    assert result.metadata["delegated_cards"] == {CARD_A: "blocked"}
    assert len(api_executor.submissions) == 1


def test_a_card_that_never_settles_ends_at_the_delegation_ceiling(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "running")
    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "1")
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0.1")
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))

    result = KubeAgentsHarness().run("check the fleet")

    assert result.errors == [
        f"{harness.DELEGATION_CEILING_MARKER}: delegated tasks did not finish within 1s: "
        f"{CARD_A} (running)"
    ]
    assert result.metadata["final_message"] == ACK
    assert len(api_executor.submissions) == 1


def test_a_running_card_at_the_ceiling_delivers_nothing_from_an_earlier_run(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429-blocked worker closes its run with the provider's error as the
    summary, and the card is unblocked to run again; a still-running card can
    also carry a stashed ``tasks.result``. Neither is the card's answer, so at
    the ceiling the card is outstanding with nothing delivered, as on the
    status-turn wait, which only ever reads a card it has seen terminal."""
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "blocked", summary="429 RESOURCE_EXHAUSTED")
    set_card(tmp_path, CARD_A, "running", result="stashed before a refused completion")
    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "1")
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0.1")
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))

    result = KubeAgentsHarness().run("check the fleet")

    assert result.errors == [
        f"{harness.DELEGATION_CEILING_MARKER}: delegated tasks did not finish within 1s: "
        f"{CARD_A} (running)"
    ]
    assert result.metadata["final_message"] == ACK
    assert "RESOURCE_EXHAUSTED" not in result.output


def test_inject_transport_delegated_worker_rate_limit_marks_run_infra(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On inject transport, when a card closes with the Hermes rate limit summary and worker did not act, mark infra."""
    build_session_store(tmp_path, created=[CARD_A])
    rate_limit_msg = f"{harness._RATE_LIMIT_REASON_PREFIX} (failure_reason=rate_limit): 429 TPM quota exhausted"
    set_card(tmp_path, CARD_A, "blocked", summary=rate_limit_msg)
    real_shell = local_shell(tmp_path, monkeypatch)

    def shell(script: str, timeout: float) -> str:
        if harness._LOGS_DIR in script:
            return f"{harness._LOG_PRESENT} {CARD_A} 0\n"
        return real_shell(script, timeout)

    monkeypatch.setattr(harness, "_agent_shell", shell)
    monkeypatch.setattr(
        harness.worker_trajectory,
        "capture",
        lambda shell, awaited, to: harness.worker_trajectory.WorkerCapture(
            entries=[],
            tokens={},
            unbilled=[],
            summary={},
        ),
    )

    result = KubeAgentsHarness().run("check the fleet")

    assert result.has_errors()
    assert result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "card on board recorded rate_limit" in result.errors[0]


def test_inject_transport_delegated_worker_rate_limit_triage_marks_run_infra(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On inject transport, when a card enters triage with the Hermes rate limit summary, mark infra."""
    build_session_store(tmp_path, created=[CARD_A])
    rate_limit_msg = f"{harness._RATE_LIMIT_REASON_PREFIX} (failure_reason=rate_limit): 429 TPM quota exhausted"
    set_card(tmp_path, CARD_A, "triage", summary=rate_limit_msg)
    real_shell = local_shell(tmp_path, monkeypatch)

    def shell(script: str, timeout: float) -> str:
        if harness._LOGS_DIR in script:
            return f"{harness._LOG_PRESENT} {CARD_A} 0\n"
        return real_shell(script, timeout)

    monkeypatch.setattr(harness, "_agent_shell", shell)
    monkeypatch.setattr(
        harness.worker_trajectory,
        "capture",
        lambda shell, awaited, to: harness.worker_trajectory.WorkerCapture(
            entries=[],
            tokens={},
            unbilled=[],
            summary={},
        ),
    )

    result = KubeAgentsHarness().run("check the fleet")

    assert result.has_errors()
    assert result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "card on board recorded rate_limit" in result.errors[0]


def test_inject_transport_delegated_worker_mid_wait_rate_limit_triage_marks_run_infra(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A card starting 'running' that transitions to 'triage' with rate limit summary during polling retires and marks infra."""
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "running")
    rate_limit_msg = f"{harness._RATE_LIMIT_REASON_PREFIX} (failure_reason=rate_limit): 429 TPM quota exhausted"

    def advance(n: int) -> None:
        if n == 2:
            set_card(tmp_path, CARD_A, "triage", summary=rate_limit_msg)

    real_shell = local_shell(tmp_path, monkeypatch, advance)

    def shell(script: str, timeout: float) -> str:
        if harness._LOGS_DIR in script:
            return f"{harness._LOG_PRESENT} {CARD_A} 0\n"
        return real_shell(script, timeout)

    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "2")
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0.01")
    monkeypatch.setattr(harness, "_agent_shell", shell)
    monkeypatch.setattr(
        harness.worker_trajectory,
        "capture",
        lambda shell, awaited, to: harness.worker_trajectory.WorkerCapture(
            entries=[],
            tokens={},
            unbilled=[],
            summary={},
        ),
    )

    result = KubeAgentsHarness().run("check the fleet")

    assert result.has_errors()
    assert result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "card on board recorded rate_limit" in result.errors[0]
    assert not any(harness.DELEGATION_CEILING_MARKER in e or "did not finish within" in e for e in result.errors)


def test_inject_transport_delegated_worker_triage_and_running_card_does_not_flap(
    api_executor: _StubGatewayServer,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A triage card carrying rate limit alongside a running card does not flap back into outstanding."""
    caplog.set_level(logging.INFO)
    build_session_store(tmp_path, created=[CARD_A, CARD_B])
    rate_limit_msg = f"{harness._RATE_LIMIT_REASON_PREFIX} (failure_reason=rate_limit): 429 TPM quota exhausted"
    set_card(tmp_path, CARD_A, "triage", summary=rate_limit_msg)
    set_card(tmp_path, CARD_B, "running")

    def advance(n: int) -> None:
        if n == 3:
            set_card(tmp_path, CARD_B, "done", result="finished task b")

    real_shell = local_shell(tmp_path, monkeypatch, advance)

    def shell(script: str, timeout: float) -> str:
        if harness._LOGS_DIR in script:
            return f"{harness._LOG_PRESENT} {CARD_A} 0\n{harness._LOG_PRESENT} {CARD_B} 0\n"
        return real_shell(script, timeout)

    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "2")
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0.01")
    monkeypatch.setattr(harness, "_agent_shell", shell)
    monkeypatch.setattr(
        harness.worker_trajectory,
        "capture",
        lambda shell, awaited, to: harness.worker_trajectory.WorkerCapture(
            entries=[],
            tokens={},
            unbilled=[],
            summary={},
        ),
    )

    result = KubeAgentsHarness().run("check the fleet")

    assert result.has_errors()
    assert result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert not any(harness.DELEGATION_CEILING_MARKER in e for e in result.errors)

    # CARD_A must not flap back into outstanding during polling.
    # While CARD_B is still running, log output must not wait on CARD_A.
    wait_logs = [
        r.message
        for r in caplog.records
        if "waiting" in r.message and "delegated tasks" in r.message
    ]
    assert wait_logs, "expected delegation wait log entries"
    assert all(CARD_A not in msg for msg in wait_logs), (
        f"CARD_A flapped into outstanding waiting logs: {wait_logs}"
    )
    assert all(CARD_B in msg for msg in wait_logs)

    # Reads:
    # Read 0: initial read
    # Read 1: initial deliverables fetch for created cards
    # Read 2: in-loop poll for awaited tasks
    # Read 3: post-loop final read for settled cards
    reads: list[str] = getattr(real_shell, "reads", [])
    assert len(reads) == 4, (
        f"expected 4 reads (initial, initial fetch, loop poll, final), got {len(reads)}"
    )
    loop_poll_script = reads[2]
    assert CARD_B in loop_poll_script


def test_inject_transport_delegated_worker_triage_does_not_deliver_result_or_drop_sibling_ceiling(
    api_executor: _StubGatewayServer,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rate-limited triage card's 429 summary is not delivered as a result and does not drop sibling ceiling marker."""
    build_session_store(tmp_path, created=[CARD_A, CARD_B])
    rate_limit_msg = f"{harness._RATE_LIMIT_REASON_PREFIX} (failure_reason=rate_limit): 429 TPM quota exhausted"
    stashed_result = "stashed completed answer from refused turn"
    set_card(tmp_path, CARD_A, "triage", summary=rate_limit_msg, result=stashed_result)
    set_card(tmp_path, CARD_B, "running")

    real_shell = local_shell(tmp_path, monkeypatch)

    def shell(script: str, timeout: float) -> str:
        if harness._LOGS_DIR in script:
            return f"{harness._LOG_PRESENT} {CARD_A} 0\n{harness._LOG_PRESENT} {CARD_B} 0\n"
        return real_shell(script, timeout)

    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "0.05")
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0.01")
    monkeypatch.setattr(harness, "_agent_shell", shell)
    monkeypatch.setattr(
        harness.worker_trajectory,
        "capture",
        lambda shell, awaited, to: harness.worker_trajectory.WorkerCapture(
            entries=[{"name": "terminal", "args": {"command": "echo test"}, "result": "ok"}],
            tokens={},
            unbilled=[],
            summary={},
        ),
    )

    result = KubeAgentsHarness().run("check the fleet")

    assert result.has_errors()
    # Sibling CARD_B outrunning the budget must receive the ceiling marker because CARD_A delivered no answer
    assert any(harness.DELEGATION_CEILING_MARKER in e for e in result.errors)
    # Neither the 429 failure reason nor the stashed result must be delivered into output as a task result
    assert "Result of delegated task" not in result.output
    assert rate_limit_msg not in result.output
    assert stashed_result not in result.output


def test_inject_transport_delegated_worker_triage_initial_exhaustion_raises_infra(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a triage card without summary exhausts all retry attempts on the initial fetch, raise transport exhausted."""
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "triage")

    call_count = 0
    real_read = board.read_session_cards

    def failing_read(shell: Any, sid: str, to: float, want: Sequence[str] = (), max_want: int = 32) -> board.SessionCards | None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return real_read(shell, sid, to, want=want, max_want=max_want)
        return None

    monkeypatch.setattr(board, "read_session_cards", failing_read)
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0.01")
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))

    result = KubeAgentsHarness().run("check the fleet")

    assert result.has_errors()
    assert result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert f"still waiting on: {CARD_A}" in result.errors[0]
    # 1 initial discovery read + 3 retry attempts on triage_initial = 4 reads total (no second loop retry cycle)
    assert call_count == 4


def test_inject_transport_delegated_worker_blocked_to_triage_transition_marks_infra(
    api_executor: _StubGatewayServer,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A card starting blocked that unblocks and enters rate-limited triage mid-wait is recognized immediately."""
    build_session_store(tmp_path, created=[CARD_A, CARD_B])
    set_card(tmp_path, CARD_A, "blocked")
    set_card(tmp_path, CARD_B, "running")
    rate_limit_msg = f"{harness._RATE_LIMIT_REASON_PREFIX} (failure_reason=rate_limit): 429 TPM quota exhausted"

    def advance(n: int) -> None:
        if n == 2:
            set_card(tmp_path, CARD_A, "triage", summary=rate_limit_msg)
            time.sleep(0.06)

    real_shell = local_shell(tmp_path, monkeypatch, advance)

    def shell(script: str, timeout: float) -> str:
        if harness._LOGS_DIR in script:
            return f"{harness._LOG_PRESENT} {CARD_A} 0\n{harness._LOG_PRESENT} {CARD_B} 0\n"
        return real_shell(script, timeout)

    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "0.05")
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0.01")
    monkeypatch.setattr(harness, "_agent_shell", shell)
    monkeypatch.setattr(
        harness.worker_trajectory,
        "capture",
        lambda shell, awaited, to: harness.worker_trajectory.WorkerCapture(
            entries=[],
            tokens={},
            unbilled=[],
            summary={},
        ),
    )

    result = KubeAgentsHarness().run("check the fleet")

    assert result.has_errors()
    assert result.errors[0].startswith(harness.INFRA_FAILURE_MARKER)
    assert "rate_limit" in result.errors[0]
    assert f"{CARD_A} (triage)" not in "\n".join(result.errors)
    assert f"{CARD_B} (running)" in "\n".join(result.errors)


def test_a_board_that_stops_answering_is_infrastructure(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_session_store(tmp_path, created=[CARD_A])
    real = local_shell(tmp_path, monkeypatch)
    calls = []

    def flaky(script: str, timeout: float) -> str:
        if board.SESSION_CARDS_PRESENT in script:
            calls.append(script)
            if len(calls) > 1:
                return "error: unable to upgrade connection"
        return real(script, timeout)

    monkeypatch.setattr(harness, "_agent_shell", flaky)

    result = KubeAgentsHarness().run("check the fleet")

    assert infra(result)
    assert "the kanban board could not be read 3 times running" in result.errors[0]


def test_an_inject_lane_settle_floors_its_purge(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settle the presubmit's inject lane takes carries the run-start floor (#4591)."""
    floor = 1_700_000_000
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "done", result="all 3 clusters healthy")
    real = local_shell(tmp_path, monkeypatch)
    purges: list[str] = []

    def clocked(script: str, timeout: float) -> str:
        if script == harness._POD_CLOCK_SCRIPT:
            return f"{floor}\n"
        if harness._shell_quote(harness._PURGE_ROWS_SCRIPT) in script:
            purges.append(script)
        return real(script, timeout)

    monkeypatch.setattr(harness, "_agent_shell", clocked)

    result = KubeAgentsHarness().run("check the fleet")

    assert not result.errors, result.errors
    (purge,) = purges
    assert purge.endswith(" ".join(harness._shell_quote(a) for a in harness._purge_argv([CARD_A], floor=floor)))


def test_a_board_that_stops_answering_floors_its_purge(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The purge on the way out of an exhausted board wait carries the run-start floor (#4591)."""
    floor = 1_700_000_000
    build_session_store(tmp_path, created=[CARD_A])
    real = local_shell(tmp_path, monkeypatch)
    calls: list[str] = []
    purges: list[str] = []

    def flaky(script: str, timeout: float) -> str:
        if script == harness._POD_CLOCK_SCRIPT:
            return f"{floor}\n"
        if harness._shell_quote(harness._PURGE_ROWS_SCRIPT) in script:
            purges.append(script)
        if board.SESSION_CARDS_PRESENT in script:
            calls.append(script)
            if len(calls) > 1:
                return "error: unable to upgrade connection"
        return real(script, timeout)

    monkeypatch.setattr(harness, "_agent_shell", flaky)

    result = KubeAgentsHarness().run("check the fleet")

    assert "the kanban board could not be read 3 times running" in result.errors[0]
    (purge,) = purges
    assert purge.endswith(" ".join(harness._shell_quote(a) for a in harness._purge_argv([CARD_A], floor=floor)))


@pytest.mark.parametrize(
    "context_id, in_store, reads",
    [
        pytest.param("", True, 0, id="a door too old to report the contextId"),
        pytest.param("ctx/odd", True, 0, id="a contextId the bridge would hash"),
        pytest.param(CONTEXT_ID, False, 1, id="a session the store does not hold (cli executor)"),
    ],
)
def test_without_the_session_the_wait_is_todays(
    api_executor: _StubGatewayServer,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    context_id: str,
    in_store: bool,
    reads: int,
) -> None:
    """Nothing in the trajectory names a card, so the old wait settles at once
    on the acknowledgement, exactly as it did before the store was read."""
    api_executor.probe_context_id = context_id
    build_session_store(tmp_path, created=[CARD_A], session=API_SESSION if in_store else "a2a-other")
    shell = local_shell(tmp_path, monkeypatch)
    monkeypatch.setattr(harness, "_agent_shell", shell)

    result = KubeAgentsHarness().run("check the fleet")

    assert not result.errors, result.errors
    assert result.metadata["final_message"] == ACK
    assert "delegated_cards" not in result.metadata
    assert len(shell.reads) == reads
    assert len(api_executor.submissions) == 1


def test_the_probe_carries_the_context_id() -> None:
    assert inject.Probe.from_body({"probe": {"contextId": CONTEXT_ID}}).context_id == CONTEXT_ID
    assert inject.Probe.from_body({"probe": {}}).context_id == ""


WORKER_ENTRY = {
    "name": "terminal",
    "args": {"command": "kubectl get nodes"},
    "result": "3 nodes",
    "status": "completed",
    "agent": "platform",
    "task": CARD_A,
}


def _capture_one_worker_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """``worker_trajectory.capture`` reading one call from the card's worker."""

    def capture(shell: Any, task_ids: list[str], timeout: float) -> Any:
        return worker_trajectory.WorkerCapture(
            entries=[dict(WORKER_ENTRY)],
            summary={"cards": {CARD_A: {"sessions": ["s1"]}}},
            tokens={"platform": {"input_tokens": 10, "output_tokens": 2}},
        )

    monkeypatch.setattr(worker_trajectory, "capture", capture)


@pytest.mark.parametrize(
    "door_shows_trace", [pytest.param(False, id="no trace"), pytest.param(True, id="trace")]
)
def test_the_workers_entries_do_not_unblind_a_record_whose_door_showed_no_trace(
    api_executor: _StubGatewayServer,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    door_shows_trace: bool,
) -> None:
    """The scorer sets a router-scope check aside on an inject record with no
    activity marker and nothing outside the envelope. A worker's entry would
    end that, grading the check against no router calls, so on such a record
    the workers' entries stay off the trajectory and a gap entry stands in
    for them; with a marker they join it."""
    if door_shows_trace:
        api_executor.probe_activity = []
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "done", result="all 3 clusters healthy")
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))
    _capture_one_worker_call(monkeypatch)

    result = KubeAgentsHarness().run("check the fleet")

    assert not result.errors, result.errors
    assert "all 3 clusters healthy" in result.metadata["final_message"]
    names = [e["name"] for e in result.trajectory]
    if door_shows_trace:
        assert "terminal" in names
        assert not scoring._inject_blind(result.trajectory)
    else:
        assert "terminal" not in names
        assert scoring._inject_blind(result.trajectory)
        assert result.metadata["worker_entries_withheld"] == 1
        # A gap entry takes their place, so a record that merges this turn
        # with one whose workers were kept does not read as a full capture.
        assert result.trajectory[-1] == worker_trajectory.gap_entry([worker_trajectory.WITHHELD_ENTRIES_GAP])
        assert not scoring._inject_workers_carried([*result.trajectory, dict(WORKER_ENTRY)])
    # The counts are not entries and do not move the scorer: they stay.
    assert result.tokens["workers"] is not None


@pytest.mark.parametrize("entries", [1, 0], ids=["entries-and-gap", "gap-only"])
def test_a_withheld_turn_keeps_the_captures_own_gap_entry(
    api_executor: _StubGatewayServer,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    entries: int,
) -> None:
    """On a door that showed no trace, only the workers' entries are withheld:
    the capture's own gap entry stays with its reasons, the count is the
    entries alone, and the withheld gap entry is added only when an entry
    was withheld."""
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "done", result="all 3 clusters healthy")
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))
    unread = "session store for platform: locked"

    def capture(shell: Any, task_ids: list[str], timeout: float) -> Any:
        return worker_trajectory.WorkerCapture(
            entries=[dict(WORKER_ENTRY)] * entries,
            summary={"cards": {CARD_A: {"sessions": ["s1"]}}, "unread": [unread]},
        )

    monkeypatch.setattr(worker_trajectory, "capture", capture)

    result = KubeAgentsHarness().run("check the fleet")

    gaps = [e for e in result.trajectory if e.get("name") == worker_trajectory.GAP_ENTRY]
    withheld_gap = worker_trajectory.gap_entry([worker_trajectory.WITHHELD_ENTRIES_GAP])
    assert worker_trajectory.gap_entry([unread]) in gaps
    assert (withheld_gap in gaps) == bool(entries)
    assert result.metadata["worker_entries_withheld"] == entries
    assert scoring._inject_blind(result.trajectory)


def test_a_withheld_turn_keeps_the_no_worker_calls_entry(
    api_executor: _StubGatewayServer,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a door that showed no trace, a card closed with no worker call keeps
    ``worker_trajectory.NO_WORKER_CALLS_ENTRY`` on the trajectory: nothing is
    withheld, no withheld gap entry is added, and the record still reads as
    blind."""
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "done", result="all 3 clusters healthy")
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))
    monkeypatch.setattr(harness, "_worker_logs", lambda awaited, to: {CARD_A: ""})
    monkeypatch.setattr(harness, "_worker_commands", lambda logs: [])
    monkeypatch.setattr(board, "read_board_cards", lambda shell, ids, to: {CARD_A: board.BoardCard("done")})

    def capture(shell: Any, task_ids: list[str], timeout: float) -> Any:
        return worker_trajectory.WorkerCapture(entries=[], summary={"cards": {CARD_A: {"sessions": ["s1"]}}})

    monkeypatch.setattr(worker_trajectory, "capture", capture)

    result = KubeAgentsHarness().run("check the fleet")

    assert worker_trajectory.no_worker_calls_entry([CARD_A]) in result.trajectory
    assert worker_trajectory.GAP_ENTRY not in [e.get("name") for e in result.trajectory]
    assert result.metadata["worker_entries_withheld"] == 0
    assert scoring._inject_blind(result.trajectory)


def _failing_first(shell: Any, failures: int) -> Any:
    """``shell`` with its first ``failures`` session-cards reads failing."""
    seen = []

    def flaky(script: str, timeout: float) -> str:
        if board.SESSION_CARDS_PRESENT in script:
            seen.append(script)
            if len(seen) <= failures:
                return "error: unable to upgrade connection"
        return shell(script, timeout)

    return flaky


def test_a_first_read_that_fails_is_retried(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "done", result="all 3 clusters healthy")
    shell = local_shell(tmp_path, monkeypatch)
    monkeypatch.setattr(harness, "_agent_shell", _failing_first(shell, 2))

    result = KubeAgentsHarness().run("check the fleet")

    assert not result.errors, result.errors
    assert f"Result of delegated task {CARD_A}:\nall 3 clusters healthy" in (
        result.metadata["final_message"]
    )


def test_a_first_read_that_never_succeeds_falls_back_and_says_so_on_the_record(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``errors`` is kept in the record and ``metadata`` is not, so the
    fallback's reason goes on ``errors``; it carries no marker, so the scorer
    still grades the reply."""
    build_session_store(tmp_path, created=[CARD_A])
    shell = local_shell(tmp_path, monkeypatch)
    monkeypatch.setattr(harness, "_agent_shell", _failing_first(shell, 99))

    result = KubeAgentsHarness().run("check the fleet")

    assert result.metadata["final_message"] == ACK
    assert result.errors == [
        f"the session store for {API_SESSION} could not be read 3 times running; the "
        "delegation wait fell back to the trajectory's cards, so a delegated answer may be "
        "graded on the acknowledgement"
    ]
    assert not infra(result)
    assert len(api_executor.submissions) == 1


def test_a_card_filed_later_joins_the_wait(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_session_store(tmp_path, created=[CARD_A, CARD_B])
    # The second create is not in the store yet: the session files it later.
    with sqlite3.connect(tmp_path / board.STORE_FILE) as conn:
        conn.execute("DELETE FROM messages WHERE role = 'tool' AND content LIKE ?", (f"%{CARD_B}%",))
    with sqlite3.connect(tmp_path / board.BOARD_FILE) as conn:
        conn.execute("DELETE FROM kanban_notify_subs WHERE task_id = ?", (CARD_B,))

    def advance(n: int) -> None:
        if n == 2:
            with sqlite3.connect(tmp_path / board.STORE_FILE) as conn:
                conn.execute(
                    "INSERT INTO messages (session_id, role, content, tool_name)"
                    " VALUES (?, 'tool', ?, 'kanban_create')",
                    (API_SESSION, json.dumps({"task_id": CARD_B})),
                )
            set_card(tmp_path, CARD_A, "done", result="fleet report")
            set_card(tmp_path, CARD_B, "running")
        if n == 3:
            set_card(tmp_path, CARD_B, "done", result="follow-up done")

    shell = local_shell(tmp_path, monkeypatch, advance)
    monkeypatch.setattr(harness, "_agent_shell", shell)

    result = KubeAgentsHarness().run("check the fleet")

    assert not result.errors, result.errors
    final = result.metadata["final_message"]
    assert f"Result of delegated task {CARD_A}:\nfleet report" in final
    assert f"Result of delegated task {CARD_B}:\nfollow-up done" in final
    assert result.metadata["delegated_cards"] == {CARD_A: "done", CARD_B: "done"}


def test_subscriptions_name_the_cards_through_the_harness(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_session_store(tmp_path, created=[CARD_A], store_creates=False)
    set_card(tmp_path, CARD_A, "done", summary="node pool resized")
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))

    result = KubeAgentsHarness().run("resize the pool")

    assert not result.errors, result.errors
    assert f"Result of delegated task {CARD_A}:\nnode pool resized" in (
        result.metadata["final_message"]
    )
    assert result.metadata["delegated_cards_source"] == f"kanban_notify_subs ({API_SESSION})"


def test_over_the_cap_the_cards_still_moving_are_the_ones_awaited(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fan-out past the cap whose first cards are already done: capping in
    filing order would keep only finished cards and skip the wait, dropping the
    running cards' results."""
    cap = harness._MAX_AWAITED_TASKS
    cards = [f"t_{n:08x}" for n in range(cap + 4)]
    build_session_store(tmp_path, created=cards)
    for tid in cards[:cap]:
        set_card(tmp_path, tid, "done", result=f"early {tid}")
    late = cards[cap:]
    for tid in late:
        set_card(tmp_path, tid, "running")

    def advance(n: int) -> None:
        if n == 2:
            for tid in late:
                set_card(tmp_path, tid, "done", result=f"late {tid}")

    shell = local_shell(tmp_path, monkeypatch, advance)
    monkeypatch.setattr(harness, "_agent_shell", shell)

    result = KubeAgentsHarness().run("audit every cluster")

    final = result.metadata["final_message"]
    for tid in late:
        assert f"Result of delegated task {tid}:\nlate {tid}" in final
    assert len(shell.reads) == 3
    assert result.errors == [f"too many delegated tasks: awaiting {cap}, ignoring 4"]


def test_a_card_the_board_does_not_know_is_dropped_not_waited_on_to_the_ceiling(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A create on another board, or a card deleted after filing, names an id
    with no row in ``kanban.db``. The status-turn wait ends that in three
    silent turns; this one drops the card after three reads with no row."""
    build_session_store(tmp_path, created=[CARD_A, CARD_B])
    set_card(tmp_path, CARD_B, "done", result="fleet report")
    with sqlite3.connect(tmp_path / board.BOARD_FILE) as conn:
        conn.execute("DELETE FROM tasks WHERE id = ?", (CARD_A,))
    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "5")
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0.05")
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))

    result = KubeAgentsHarness().run("check the fleet")

    assert result.errors == [
        f"card {CARD_A} not on the board after 3 reads; dropped from the delegation wait, "
        "nothing graded for it"
    ]
    assert f"Result of delegated task {CARD_B}:\nfleet report" in result.metadata["final_message"]
    assert CARD_A not in result.metadata["final_message"]
    assert result.metadata["delegated_cards_missing"] == [CARD_A]



def _adopted_card_run(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, created_at: int, floor: int):
    """CARD_A is on the board at the first read, running, then gone: a purge owing it deleted it."""
    build_session_store(tmp_path, created=[CARD_A, CARD_B])
    set_card(tmp_path, CARD_A, "running")
    set_card(tmp_path, CARD_B, "done", result="fleet report")
    with sqlite3.connect(tmp_path / board.BOARD_FILE) as conn:
        conn.execute("UPDATE tasks SET created_at = ? WHERE id = ?", (created_at, CARD_A))

    def purge_after_first_read(n: int) -> None:
        if n == 2:
            with sqlite3.connect(tmp_path / board.BOARD_FILE) as conn:
                conn.execute("DELETE FROM tasks WHERE id = ?", (CARD_A,))

    real = local_shell(tmp_path, monkeypatch, purge_after_first_read)

    def clocked(script: str, timeout: float) -> str:
        return f"{floor}\n" if script == harness._POD_CLOCK_SCRIPT else real(script, timeout)

    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "5")
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0.05")
    monkeypatch.setattr(harness, "_agent_shell", clocked)
    return KubeAgentsHarness().run("check the fleet")


def test_an_earlier_runs_card_deleted_mid_wait_is_named_as_adopted_not_lost(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4794: this run's create was handed an earlier repetition's card by its key, and that card's
    owed purge deleted it before the wait read it settled. The record says the run was not independent,
    and carries the marker the scorer sets such a repetition aside on (#4658)."""
    floor = 1_700_000_000
    result = _adopted_card_run(tmp_path, monkeypatch, created_at=floor - 60, floor=floor)

    marker, error = result.errors
    assert marker.startswith(f"{harness.NOT_INDEPENDENT_MARKER}: awaited card {CARD_A} was filed before this run")
    assert error.startswith(f"card {CARD_A} not on the board after 3 reads; dropped from the delegation wait")
    assert "filed before this run started, so this run did not file it" in error
    assert "this repetition is not independent" in error
    assert result.metadata["delegated_cards_missing"] == [CARD_A]


def test_a_card_of_this_runs_own_that_vanishes_keeps_the_plain_message(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    floor = 1_700_000_000
    result = _adopted_card_run(tmp_path, monkeypatch, created_at=floor + 5, floor=floor)

    assert result.errors == [
        f"card {CARD_A} not on the board after 3 reads; dropped from the delegation wait, "
        "nothing graded for it"
    ]




def test_an_earlier_runs_card_past_the_cap_deleted_before_its_promotion_is_still_named(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cap holds CARD_B back while its row is still read; CARD_A and CARD_B are then deleted.
    CARD_KEEP keeps the wait going, so the slot CARD_A frees promotes CARD_B with no row left, and
    CARD_B drops out too. Its creation time comes from the read that had its row, so it is still
    named as not this run's."""
    floor = 1_700_000_000
    keep = "t_0000beef"
    monkeypatch.setattr(harness, "_MAX_AWAITED_TASKS", 2)
    build_session_store(tmp_path, created=[CARD_A, keep, CARD_B])
    for tid, created_at in ((CARD_A, floor + 5), (keep, floor + 5), (CARD_B, floor - 60)):
        set_card(tmp_path, tid, "running")
        with sqlite3.connect(tmp_path / board.BOARD_FILE) as conn:
            conn.execute("UPDATE tasks SET created_at = ? WHERE id = ?", (created_at, tid))

    def board_moves(n: int) -> None:
        with sqlite3.connect(tmp_path / board.BOARD_FILE) as conn:
            if n == 2:
                conn.execute("DELETE FROM tasks WHERE id IN (?, ?)", (CARD_A, CARD_B))
            if n == 12:
                conn.execute("UPDATE tasks SET status = 'done', result = 'kept going' WHERE id = ?", (keep,))

    real = local_shell(tmp_path, monkeypatch, board_moves)

    def clocked(script: str, timeout: float) -> str:
        return f"{floor}\n" if script == harness._POD_CLOCK_SCRIPT else real(script, timeout)

    monkeypatch.setenv("AGENT_DELEGATION_TIMEOUT", "5")
    monkeypatch.setenv("AGENT_DELEGATION_POLL_INTERVAL", "0.05")
    monkeypatch.setattr(harness, "_agent_shell", clocked)
    with caplog.at_level(logging.WARNING, logger=harness._log.name):
        result = KubeAgentsHarness().run("check the fleet")

    (b_error,) = [e for e in result.errors if e.startswith(f"card {CARD_B} ")]
    assert "this repetition is not independent" in b_error
    (a_error,) = [e for e in result.errors if e.startswith(f"card {CARD_A} ")]
    assert "not independent" not in a_error
    assert any(r.getMessage().startswith(f"awaited card {CARD_B} ") for r in caplog.records)

def test_an_earlier_runs_card_that_settles_is_graded_and_logged_as_not_this_runs(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The commoner #4794 case: the earlier run's card stays and is graded as this run's answer. The
    build log names the card this run did not file, and errors carries only the marker the scorer
    sets the repetition aside on (#4658)."""
    floor = 1_700_000_000
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "done", result="all 3 clusters healthy")
    with sqlite3.connect(tmp_path / board.BOARD_FILE) as conn:
        conn.execute("UPDATE tasks SET created_at = ? WHERE id = ?", (floor - 60, CARD_A))
    real = local_shell(tmp_path, monkeypatch)

    def clocked(script: str, timeout: float) -> str:
        return f"{floor}\n" if script == harness._POD_CLOCK_SCRIPT else real(script, timeout)

    monkeypatch.setattr(harness, "_agent_shell", clocked)
    with caplog.at_level(logging.WARNING, logger=harness._log.name):
        result = KubeAgentsHarness().run("check the fleet")

    assert result.errors == [
        f"{harness.NOT_INDEPENDENT_MARKER}: awaited card {CARD_A} was filed before this run started, so this "
        "run did not file it (most likely an earlier repetition's card, handed back by its idempotency key)"
    ]
    assert f"Result of delegated task {CARD_A}:\nall 3 clusters healthy" in result.metadata["final_message"]
    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith(f"awaited card {CARD_A} ")]
    assert "this repetition is not independent" in line


def test_one_cap_counts_every_card_and_awaits_the_moving_ones_first(
    api_executor: _StubGatewayServer, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 100-card fan-out whose first 70 are done: the cap is the harness's,
    its message counts all 100, and the 30 still moving are the ones awaited."""
    cap = harness._MAX_AWAITED_TASKS
    cards = [f"t_{n:08x}" for n in range(100)]
    build_session_store(tmp_path, created=cards)
    for tid in cards[:70]:
        set_card(tmp_path, tid, "done", result=f"early {tid}")
    late = cards[70:]
    for tid in late:
        set_card(tmp_path, tid, "running")

    def advance(n: int) -> None:
        if n == 2:
            for tid in late:
                set_card(tmp_path, tid, "done", result=f"late {tid}")

    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch, advance))

    result = KubeAgentsHarness().run("audit every cluster")

    assert result.errors == [f"too many delegated tasks: awaiting {cap}, ignoring {100 - cap}"]
    final = result.metadata["final_message"]
    for tid in late:
        assert f"Result of delegated task {tid}:\nlate {tid}" in final


# --------------------------------------------------------------------------
# The model time through the door (model_time.py). The write takes the
# conversation's session and the door's word on who ran the turn off the
# result _inject_result builds. These run that whole path, from the door's
# reply to the timing file, with the front-door script under sh on planted
# stores, so a key renamed at the writer or at the reader shows here.

from test_model_time import (  # noqa: E402 -- the span store's layout lives with the read's tests
    FLOOR as DOOR_POD_CLOCK,
    NANOS,
    _span,
    _span_store,
)

# The opening turn as hermes and the plugin leave it in the front door's
# stores: its user message and two model calls, each begun inside the second
# after the pod's clock was read.
DOOR_CALL_MS = 1105.0
DOOR_CALL_STARTS_NS = (100_000_000, 300_000_000)
DOOR_USER_MESSAGE_AFTER_CLOCK = 0.05
DOOR_MODEL_SECONDS = 2.21
DOOR_SESSION_POD = "chat-warm-1"


@pytest.fixture
def timed_door(api_executor: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """The timing file of a run through a door whose conversation's session holds one opening turn."""
    build_session_store(tmp_path, created=[])
    with sqlite3.connect(tmp_path / board.STORE_FILE) as conn:
        conn.execute(
            "UPDATE messages SET timestamp = ? WHERE role = 'user'",
            (DOOR_POD_CLOCK + DOOR_USER_MESSAGE_AFTER_CLOCK,),
        )
    calls = []
    for after in DOOR_CALL_STARTS_NS:
        began = DOOR_POD_CLOCK * NANOS + after
        calls.append(
            _span(
                "api.model-default",
                API_SESSION,
                DOOR_CALL_MS,
                start_time_unix_nano=began,
                end_time_unix_nano=began + int(DOOR_CALL_MS * 1e6),
            )
        )
    _span_store(tmp_path / model_time.SPAN_STORE, calls)
    cards = local_shell(tmp_path, monkeypatch)
    monkeypatch.setattr(worker_trajectory, "DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(worker_trajectory, "HERMES_PYTHON", sys.executable)

    def shell(script: str, timeout: float) -> str:
        if script == harness._POD_CLOCK_SCRIPT:
            return f"{DOOR_POD_CLOCK}\n"
        if model_time.READ_PRESENT not in script:
            return cards(script, timeout)
        proc = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
        return proc.stdout

    monkeypatch.setattr(harness, "_agent_shell", shell)
    target = tmp_path / "timing.json"
    monkeypatch.setenv("KUBE_AGENTS_TIMING_FILE", str(target))
    return target


@pytest.mark.parametrize(
    ("session_pod", "child_count", "key", "why"),
    [
        ("", 0, model_time.SECONDS_KEY, None),
        (None, 0, model_time.PARTIAL_KEY, [harness._WHY_DOOR_SILENT]),
        ("", 1, model_time.PARTIAL_KEY, [harness._WHY_DOOR_SILENT]),
        (DOOR_SESSION_POD, 0, model_time.PARTIAL_KEY, [harness._WHY_DOOR_SILENT]),
    ],
    ids=["the-platform-agent-alone", "a-door-that-does-not-say", "a-child-task", "a-session-pod"],
)
def test_a_turn_through_the_door_writes_its_model_time(
    timed_door: Any,
    api_executor: _StubGatewayServer,
    session_pod: str | None,
    child_count: int,
    key: str,
    why: list[str] | None,
) -> None:
    """As ``llm_s`` only on the door's own word that the platform agent ran the turn alone."""
    api_executor.probe_session_pod = session_pod
    api_executor.probe_child_count = child_count

    result = KubeAgentsHarness().run("how long?")

    assert not result.errors, result.errors
    timing = json.loads(timed_door.read_text(encoding="utf-8"))
    assert timing.pop("turn1_s") >= 0
    assert timing.pop(model_time.WHY_KEY, None) == why
    assert timing == {key: DOOR_MODEL_SECONDS, model_time.CALLS_KEY: len(DOOR_CALL_STARTS_NS)}


# --------------------------------------------------------------------------
# A stopped ask (stop_hook.py): the opening POST and the `stop` the harness
# sends after it. _stop_after_first_card is replaced with a seam that sets
# the stub up for the stop and calls send_stop, so these tests read what the
# door was sent and what the closure answered, not the board.

STOPPED_ASK = f"{stop_hook.STOP_DIRECTIVE} observe=60\nscale checkout-gateway to 4"


def run_stopped_ask(
    stub: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, arrange: Any = None
) -> tuple[Any, list[Any]]:
    """Run STOPPED_ASK; ``arrange(stub)`` runs before the stop is sent.
    Returns the result and what send_stop answered."""
    stub.entries = completed_transcript(stub.task_id, "filed a card")
    answers: list[Any] = []

    def seam(self: Any, result: Any, session_id: str, stop: Any, *, send_stop: Any, poll_interval: float) -> None:
        if arrange is not None:
            arrange(stub)
        answers.append(send_stop())

    monkeypatch.setattr(KubeAgentsHarness, "_stop_after_first_card", seam)
    return KubeAgentsHarness().run(STOPPED_ASK), answers


def refuse_no_task(stub: _StubGatewayServer) -> None:
    """The door's answer to a stop it took: no task started."""
    stub.accept_submissions = False
    stub.refusal_code = inject.REFUSAL_NO_TASK


def test_a_stopped_ask_posts_the_ask_without_its_directive(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_stopped_ask(stub_gateway, monkeypatch, refuse_no_task)

    assert stub_gateway.submissions[0]["text"] == "scale checkout-gateway to 4"


def test_the_stop_is_the_word_on_the_same_conversation_under_its_own_message_id(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, answers = run_stopped_ask(stub_gateway, monkeypatch, refuse_no_task)

    opening, stop = stub_gateway.submissions[0], stub_gateway.submissions[-1]
    assert stop["text"] == stop_hook.STOP_WORD
    # The door answers with its prefixed key, which the stop sends back as is,
    # as the status turns do; the gateway takes a key that already carries
    # the prefix unchanged, so both name one conversation.
    assert stop["conversation"] == "inject:" + opening["conversation"]
    assert stop["messageId"] == opening["messageId"] + harness._INJECT_STOP_SUFFIX
    assert answers[0][0] is True


def test_a_stop_the_gateway_minted_a_task_for_is_cancelled_and_fails(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    cancels_before: list[int] = []

    _, answers = run_stopped_ask(
        stub_gateway, monkeypatch, lambda stub: cancels_before.append(len(stub.cancels))
    )

    ok, detail = answers[0]
    assert ok is False
    assert "started task" in detail
    assert len(stub_gateway.cancels) > cancels_before[0]


def test_a_stop_refused_for_another_reason_fails_with_the_refusal(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unverified(stub: _StubGatewayServer) -> None:
        stub.accept_submissions = False
        stub.refusal_code = inject.REFUSAL_UNVERIFIED_AUTHOR
        stub.refusal_note = "who are you"

    _, answers = run_stopped_ask(stub_gateway, monkeypatch, unverified)

    ok, detail = answers[0]
    assert ok is False
    assert detail == f"{inject.refusal_detail(inject.REFUSAL_UNVERIFIED_AUTHOR)}: who are you"


def test_a_stop_the_door_never_carried_is_infrastructure(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(self: Any) -> str:
        raise inject.InjectUnavailable("connection refused")

    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "filed a card")

    def seam(self: Any, result: Any, session_id: str, stop: Any, *, send_stop: Any, poll_interval: float) -> None:
        monkeypatch.setattr(inject.InjectTask, "submit", unavailable)
        send_stop()

    monkeypatch.setattr(KubeAgentsHarness, "_stop_after_first_card", seam)

    result = KubeAgentsHarness().run(STOPPED_ASK)

    assert infra(result)
    assert "the stop could not reach the gateway" in result.errors[0]


def test_a_stop_that_drops_once_in_transport_is_retried(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opening exchange and the status turns retry a retryable transport
    failure; the stop does too, under its own message id, which the door
    dedupes on."""
    real_submit = inject.InjectTask.submit
    drops: list[int] = []

    def flaky(self: Any) -> str:
        if self.prompt == stop_hook.STOP_WORD and not drops:
            drops.append(1)
            raise inject.InjectUnavailable("connection reset", retryable=True)
        return real_submit(self)

    def arrange(stub: _StubGatewayServer) -> None:
        refuse_no_task(stub)
        monkeypatch.setattr(inject.InjectTask, "submit", flaky)

    _, answers = run_stopped_ask(stub_gateway, monkeypatch, arrange)

    assert drops == [1]
    assert answers[0][0] is True


def test_a_stop_answered_by_a_standby_waits_its_retry_after(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop's retry waits a standby's Retry-After before it respawns, as
    the opening exchange's does."""
    real_submit = inject.InjectTask.submit
    drops: list[int] = []
    sleeps: list[float] = []
    real_sleep = time.sleep

    def flaky(self: Any) -> str:
        if self.prompt == stop_hook.STOP_WORD and not drops:
            drops.append(1)
            raise inject.InjectUnavailable("HTTP 503: standby", retryable=True, answered=True, retry_after=2.0)
        return real_submit(self)

    def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        real_sleep(min(seconds, 0.01))

    def arrange(stub: _StubGatewayServer) -> None:
        refuse_no_task(stub)
        monkeypatch.setattr(inject.InjectTask, "submit", flaky)
        monkeypatch.setattr(harness.time, "sleep", _sleep)

    _, answers = run_stopped_ask(stub_gateway, monkeypatch, arrange)

    assert drops == [1]
    assert 2.0 in sleeps, sleeps
    assert answers[0][0] is True


def test_a_failed_read_after_a_standbys_503_moves_off_the_owned_forward(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owned forward is the replica that just answered as a standby: a
    respawn whose lease read fails goes to the Service, not back to it."""
    monkeypatch.delenv("AGENT_INJECT_URL")
    monkeypatch.delenv("AGENT_INJECT_SERVICE", raising=False)
    monkeypatch.delenv("AGENT_SERVICE_NAME", raising=False)
    monkeypatch.setenv("AGENT_INJECT_LOCAL_PORT", str(stub_gateway.server_address[1]))
    calls: list[tuple[str, str | None]] = []
    monkeypatch.setattr(harness, "_ensure_port_forward", lambda port, *, service=None, remote_port=0: calls.append(("ensure", service)))
    monkeypatch.setattr(harness, "_reset_port_forward", lambda port, *, service=None, remote_port=0: calls.append(("reset", service)))
    monkeypatch.setattr(harness, "_owned_forward_target", lambda port: "pod/platform-agent-a2a-gateway-a")
    monkeypatch.setattr(harness, "_gateway_door_target", lambda agent_service, service: None)
    monkeypatch.setattr(harness.time, "sleep", lambda seconds: None)
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.poll_status = 503
    stub_gateway.poll_retry_after = "2"
    stub_gateway.poll_failures = 1
    stub_gateway.poll_fail_after_seconds = 0.5
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    KubeAgentsHarness().run("take your time")

    assert ("reset", "svc/platform-agent-a2a-inject") in calls, calls


# A mid-turn stop (stop_hook.MID_TURN_DIRECTIVE): the `stop` goes from the
# opening exchange's polls while the task is working, before its terminal.

MID_TURN_ASK = f"{stop_hook.MID_TURN_DIRECTIVE} after=0.5 observe=60\nscale checkout-gateway to 4"
# How many reads the stub had served when the last mid-turn stop went.
polls_at_stop: list[int] = []


def run_mid_turn_ask(
    stub: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, *, finish_first: bool = False
) -> tuple[Any, list[Any], list[bool]]:
    """Run MID_TURN_ASK against a task that runs until the stop cancels it
    (or, ``finish_first``, completes at once). Returns the result, what the
    stop seam was handed, and, per stop sent, whether the opening task was
    still running when it went."""
    if finish_first:
        stub.entries = completed_transcript(stub.task_id, "filed a card")
    else:
        stub.entries = running_transcript(stub.task_id)
    real_submit = inject.InjectTask.submit
    running_at_stop: list[bool] = []
    polls_at_stop.clear()

    def submit(self: Any) -> str:
        if self.prompt == stop_hook.STOP_WORD:
            running_at_stop.append(not any(e["kind"] == inject.ENTRY_TERMINAL for e in stub.entries))
            polls_at_stop.append(len(stub.polls))
            refuse_no_task(stub)
            stub.entries = stub.entries + [
                entry(len(stub.entries) + 1, inject.ENTRY_TERMINAL, taskId=stub.task_id, state="canceled",
                      source=inject.TERMINAL_SOURCE_EXECUTOR),
            ]
        return real_submit(self)

    monkeypatch.setattr(inject.InjectTask, "submit", submit)
    answers: list[Any] = []

    def seam(self: Any, result: Any, session_id: str, stop: Any, *, send_stop: Any, poll_interval: float) -> None:
        answers.append(send_stop())

    monkeypatch.setattr(KubeAgentsHarness, "_stop_after_first_card", seam)
    return KubeAgentsHarness().run(MID_TURN_ASK), answers, running_at_stop


def test_a_mid_turn_stop_goes_while_the_opening_task_runs(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, answers, running_at_stop = run_mid_turn_ask(stub_gateway, monkeypatch)

    assert stub_gateway.submissions[0]["text"] == "scale checkout-gateway to 4"
    assert stub_gateway.submissions[-1]["text"] == stop_hook.STOP_WORD
    assert running_at_stop == [True]
    assert answers[0][0] is True


def test_a_turn_that_ends_before_the_mid_turn_stop_sends_none(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, answers, running_at_stop = run_mid_turn_ask(stub_gateway, monkeypatch, finish_first=True)

    assert running_at_stop == []
    assert answers[0] == (False, "the opening turn ended before the stop could land while it ran")


@pytest.mark.parametrize("hooked", [False, True])
def test_a_stream_terminal_ends_the_wait_with_or_without_a_poll_hook(
    stub_gateway: _StubGatewayServer, hooked: bool
) -> None:
    """A status turn awaits with no hook and the opening exchange with one;
    the read that finds the stream terminal ends either wait at once rather
    than at the deadline."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "the answer")
    stub_gateway.executor_states = ["completed"]
    stub_gateway.probe_final = True
    stub_gateway.probe_terminal_source = inject.TERMINAL_SOURCE_EXECUTOR
    task = inject.InjectTask(
        base_url=f"http://127.0.0.1:{stub_gateway.server_address[1]}",
        conversation=CONVERSATION,
        prompt="quick one",
        token=TOKEN,
    )
    task_id = task.submit()
    polled: list[Any] = []
    started = time.monotonic()

    exchange = task.await_terminal(
        task_id, deadline=started + 60.0, on_poll=polled.append if hooked else None
    )

    assert exchange.outcome == inject.OUTCOME_STREAM_TERMINAL
    assert time.monotonic() - started < 30.0


def test_a_mid_turn_stop_caps_the_reads_until_it_goes(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long poll would hold the stop up to 30 s past its delay, so the
    opening exchange's reads block at most a second until it has gone."""
    run_mid_turn_ask(stub_gateway, monkeypatch)

    before = stub_gateway.polls[: polls_at_stop[-1]]
    opening = [p for p in before if p["probe"] and p["task"] == stub_gateway.task_id]
    assert opening and all(p["wait"] <= 1 for p in opening)



# A stop after the first card on the session front door (gke-labs#8120): the
# opening turn there ends only after the cards its chain waits for, so the
# `stop` goes from the opening exchange's polls once the board shows a card.

CHAIN_CONTEXT = "a2a-ctx-chain"


def run_chain_stopped_ask(
    stub: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, *, route: str, reads: list[Any],
    finish_after: float | None = None, poll_cap: float = 0.05, door_takes_stop: bool = True,
    stop_reason: str = "", results: list[Any] | None = None, finish_dropped: bool = False,
) -> tuple[list[Any], list[bool], list[str]]:
    """Run STOPPED_ASK against a task that runs until a stop cancels it (or,
    ``finish_after`` seconds in, completes), on a door that reports ``route``. ``reads`` are the board reads in order (the
    last repeats); once they run out on a door that sends no stop mid-chain,
    the task completes. Returns what the stop seam was handed, per stop sent
    whether the opening task was still running, and the sessions read. A stop
    that lands on a running task cancels it with ``stop_reason``; ``results``
    takes the run's result. ``finish_dropped`` makes ``finish_after`` end the
    task as one the bridge dropped from its queue."""
    stub.entries = running_transcript(stub.task_id)
    if finish_after is not None:
        done = completed_transcript(stub.task_id, "filed a card")
        if finish_dropped:
            done = stub.entries + [
                entry(len(stub.entries) + 1, inject.ENTRY_TERMINAL, taskId=stub.task_id, state="canceled",
                      source=inject.TERMINAL_SOURCE_EXECUTOR, reason=QUEUE_CANCEL_REASON),
            ]
        timer = threading.Timer(finish_after, lambda: setattr(stub, "entries", done))
        timer.daemon = True
        timer.start()
    stub.probe_route = route
    stub.probe_context_id = CHAIN_CONTEXT
    monkeypatch.setattr(harness, "_CHAIN_STOP_POLL_SECONDS", poll_cap)
    real_submit = inject.InjectTask.submit
    running_at_stop: list[bool] = []
    sessions: list[str] = []
    polls_at_stop.clear()

    def read(shell: Any, session_id: str, timeout: float, **_: Any) -> Any:
        sessions.append(session_id)
        got = reads[min(len(sessions), len(reads)) - 1]
        if got is FINISH:
            stub.entries = completed_transcript(stub.task_id, "opened the pull request")
            return None
        if got is DROPPED:
            stub.entries = stub.entries + [
                entry(len(stub.entries) + 1, inject.ENTRY_TERMINAL, taskId=stub.task_id, state="canceled",
                      source=inject.TERMINAL_SOURCE_EXECUTOR, reason=QUEUE_CANCEL_REASON),
            ]
            return None
        return got

    def submit(self: Any) -> str:
        if self.prompt == stop_hook.STOP_WORD:
            running = not any(e["kind"] == inject.ENTRY_TERMINAL for e in stub.entries)
            running_at_stop.append(running)
            polls_at_stop.append(len(stub.polls))
            if not door_takes_stop:
                return real_submit(self)
            refuse_no_task(stub)
            if running:
                stub.entries = stub.entries + [
                    entry(len(stub.entries) + 1, inject.ENTRY_TERMINAL, taskId=stub.task_id, state="canceled",
                          source=inject.TERMINAL_SOURCE_EXECUTOR, reason=stop_reason),
                ]
        return real_submit(self)

    monkeypatch.setattr(harness.board, "read_session_cards", read)
    monkeypatch.setattr(inject.InjectTask, "submit", submit)
    answers: list[Any] = []

    def seam(self: Any, result: Any, session_id: str, stop: Any, *, send_stop: Any, poll_interval: float) -> None:
        answers.append(send_stop())

    monkeypatch.setattr(KubeAgentsHarness, "_stop_after_first_card", seam)
    result = KubeAgentsHarness().run(STOPPED_ASK)
    if results is not None:
        results.append(result)
    return answers, running_at_stop, sessions


# A board read that ends the opening task instead of answering.
FINISH = object()
# A board read during which the bridge drops the opening task from its queue.
DROPPED = object()
# The reason line the bridge writes for a task it drops from its queue.
QUEUE_CANCEL_REASON = f"reason: {inject.REASON_CANCELED_BEFORE_START}"
# A reason line for an executor that broke around the task.
BROKEN_EXECUTOR_REASON = "reason: bridge-shutdown"


def _board(card_ids: list[str], *, found: bool = True) -> Any:
    return harness.board.SessionCards(
        session_found=found, source="state.db", card_ids=card_ids,
        cards={t: {"status": "running"} for t in card_ids},
    )


def test_on_the_session_door_the_stop_goes_while_the_chain_runs_once_a_card_shows(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers, running_at_stop, sessions = run_chain_stopped_ask(
        stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, reads=[_board([]), _board(["t_1"])]
    )

    assert running_at_stop == [True]
    assert [s["text"] for s in stub_gateway.submissions].count(stop_hook.STOP_WORD) == 1
    assert answers[0][0] is True
    assert len(sessions) == 2 and set(sessions) == {harness.board.api_session_id(CHAIN_CONTEXT)}


def test_a_chain_stop_that_drops_a_queued_task_is_left_to_the_stop_hook_to_grade(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bridge answers the stop for a task still in its queue with
    canceled-before-start. After this harness's own stop that is the stop's
    doing, and the hook that reads the board still decides the run."""
    results: list[Any] = []
    answers, running_at_stop, _ = run_chain_stopped_ask(
        stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, reads=[_board(["t_1"])],
        stop_reason=QUEUE_CANCEL_REASON, results=results,
    )

    assert running_at_stop == [True]
    assert answers == [(True, answers[0][1])]
    assert not any(harness.INFRA_FAILURE_MARKER in e for e in results[0].errors)


def test_a_queued_task_dropped_with_no_chain_stop_sent_stays_infrastructure(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    results: list[Any] = []
    answers, running_at_stop, _ = run_chain_stopped_ask(
        stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, reads=[_board([]), DROPPED], results=results,
    )

    assert running_at_stop == [] and answers == []
    assert any(harness.INFRA_FAILURE_MARKER in e for e in results[0].errors)


def test_a_chain_stop_does_not_excuse_an_executor_that_broke(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the queue drop is the stop's result: any other infrastructure
    reason after the stop is still infrastructure."""
    results: list[Any] = []
    answers, running_at_stop, _ = run_chain_stopped_ask(
        stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, reads=[_board(["t_1"])],
        stop_reason=BROKEN_EXECUTOR_REASON, results=results,
    )

    assert running_at_stop == [True] and answers == []
    assert any(harness.INFRA_FAILURE_MARKER in e for e in results[0].errors)


def test_a_chain_stop_the_door_did_not_take_does_not_excuse_a_queue_drop(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    results: list[Any] = []
    answers, _, _ = run_chain_stopped_ask(
        stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, reads=[_board(["t_1"])], finish_after=0.5,
        finish_dropped=True, door_takes_stop=False, results=results,
    )

    assert [s["text"] for s in stub_gateway.submissions].count(stop_hook.STOP_WORD) == 1
    assert answers == []
    assert any(harness.INFRA_FAILURE_MARKER in e for e in results[0].errors)


@pytest.mark.parametrize("unseen", [None, _board([], found=False), _board([])])
def test_on_the_session_door_no_stop_goes_before_a_card_shows(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch, unseen: Any
) -> None:
    """A failed read, a session the store does not know yet and a session
    with no card all wait; a chain that then ends takes the stop after it."""
    answers, running_at_stop, _ = run_chain_stopped_ask(
        stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, reads=[unseen, unseen, FINISH]
    )

    assert running_at_stop == [False]
    assert answers[0][0] is True


def test_on_the_platform_door_the_stop_still_goes_after_the_turn_and_reads_no_board(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers, running_at_stop, sessions = run_chain_stopped_ask(
        stub_gateway, monkeypatch, route=inject.ROUTE_PLATFORM, reads=[_board(["t_1"])], finish_after=0.5
    )

    assert sessions == []
    assert running_at_stop == [False]
    assert answers[0][0] is True


def test_a_chain_stop_caps_the_reads_until_it_goes(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long poll would hold the stop up to 30 s past the card, so the
    opening exchange's reads block at most the poll cap until it has gone."""
    run_chain_stopped_ask(
        stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, reads=[_board([]), _board(["t_1"])], poll_cap=2.0,
    )

    before = stub_gateway.polls[: polls_at_stop[-1]]
    opening = [p for p in before if p["probe"] and p["task"] == stub_gateway.task_id]
    assert opening and all(p["wait"] <= 2 for p in opening)


def test_the_board_is_read_no_more_often_than_the_chain_stops_poll_cap(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each board read is an exec on the pod, so reads the exchange makes
    inside one poll cap share a single board read."""
    _, _, sessions = run_chain_stopped_ask(
        stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, reads=[_board([])], finish_after=0.5,
        poll_cap=30.0,
    )

    assert len(sessions) == 1


def test_a_stop_the_door_took_for_an_ask_mid_chain_is_reported_not_sent_again(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The door started a task for the word: the stop's answer is kept as a
    miss, and no second stop follows the turn."""
    answers, _, _ = run_chain_stopped_ask(
        stub_gateway, monkeypatch, route=inject.ROUTE_SESSION, reads=[_board(["t_1"])], finish_after=0.5,
        door_takes_stop=False,
    )

    assert [s["text"] for s in stub_gateway.submissions].count(stop_hook.STOP_WORD) == 1
    assert answers[0][0] is False


def test_a_stop_the_door_could_not_carry_mid_chain_is_raised_at_the_stop(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The transport error is kept and raised where the stop is recorded, so
    the run is infrastructure and no second stop is sent."""
    real_submit = inject.InjectTask.submit
    tries: list[int] = []

    def submit(self: Any) -> str:
        if self.prompt == stop_hook.STOP_WORD:
            tries.append(1)
            stub_gateway.entries = completed_transcript(stub_gateway.task_id, "opened the pull request")
            raise inject.InjectUnavailable("HTTP 400: refused", retryable=False)
        return real_submit(self)

    stub_gateway.entries = running_transcript(stub_gateway.task_id)
    stub_gateway.probe_route = inject.ROUTE_SESSION
    stub_gateway.probe_context_id = CHAIN_CONTEXT
    monkeypatch.setattr(harness, "_CHAIN_STOP_POLL_SECONDS", 0.05)
    monkeypatch.setattr(harness.board, "read_session_cards", lambda *a, **k: _board(["t_1"]))
    monkeypatch.setattr(inject.InjectTask, "submit", submit)
    raised: list[str] = []

    def seam(self: Any, result: Any, session_id: str, stop: Any, *, send_stop: Any, poll_interval: float) -> None:
        with pytest.raises(harness._TransportError) as exc:
            send_stop()
        raised.append(str(exc.value))

    monkeypatch.setattr(KubeAgentsHarness, "_stop_after_first_card", seam)
    KubeAgentsHarness().run(STOPPED_ASK)

    assert tries == [1]
    assert raised and "the stop could not reach the gateway" in raised[0]


# --- The front door's token usage. The executor publishes each turn's usage
# artifact before its terminal, the door's probe carries the task's total
# (``usage``), and the harness maps its two counts into the record's
# top-level buckets. A door older than the field sends no key, and the
# buckets stay null with the note saying why.

USAGE = {"model": "gemini-2.5-pro", "inputTokens": 1500, "outputTokens": 200, "durationMs": 9000}


def test_the_front_doors_usage_fills_the_top_level_buckets(stub_gateway: _StubGatewayServer) -> None:
    """``input``, ``output`` and their ``total`` from the probe; ``cached``
    and ``reasoning`` stay null, since Hermes reports no split."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "all quiet")
    stub_gateway.probe_usage = USAGE

    result = KubeAgentsHarness().run("watch it")

    assert result.output == "all quiet"
    assert result.tokens == {
        "input": 1500,
        "cached": None,
        "cache_write": None,
        "reasoning": None,
        "output": 200,
        "total": 1700,
    }
    assert result.metadata["tokens_note"] == harness._INJECT_TOKENS_NOTE


def test_a_door_that_reports_no_usage_leaves_the_buckets_null(stub_gateway: _StubGatewayServer) -> None:
    """A gateway older than the field: no ``usage`` key, every bucket null,
    and the note on the result says what the nulls mean. The stub's answer
    to the usage read does not name the task, and the note's cause says that."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "all quiet")

    result = KubeAgentsHarness().run("watch it")

    assert all(v is None for v in result.tokens.values())
    assert result.metadata["tokens_note"] == null_note(inject.USAGE_READ_UNANSWERED)


def null_note(how: str) -> str:
    """The note on a record with no front door usage, by how the read went."""
    return (
        harness._INJECT_TOKENS_NOTE
        + harness._INJECT_TOKENS_CAUSE_PREFIX
        + harness._INJECT_TOKENS_CAUSE_NOTES[how]
    )


def usage_read_fold(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[..., dict[str, Any]], *, budget: float = 30
) -> inject.Fold:
    """The fold of a wait whose relay posted the terminal, the usage read
    after it answered by ``answer``."""
    task = inject.InjectTask(base_url="http://127.0.0.1:1", conversation="c", prompt="p", token="t")
    monkeypatch.setattr(inject, "POLL_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(task, "_poll", lambda *args, **kwargs: {
        "entries": completed_transcript("task-1", "done"),
        "lastSeq": 6,
        "probe": {"active": False, "taskId": "task-1", "final": True, "executorState": "completed"},
    })
    monkeypatch.setattr(inject, "_request", answer)
    return task.await_terminal("task-1", deadline=time.monotonic() + budget).fold


def test_every_way_the_usage_read_can_go_has_a_cause_text() -> None:
    """The states live in the transport and the texts in the harness: a state
    with no text would lose the result to a ``KeyError``."""
    states = {
        value for name, value in vars(inject).items()
        if name.startswith("USAGE_READ_") and isinstance(value, str)
    }
    assert states == set(harness._INJECT_TOKENS_CAUSE_NOTES)
    assert inject.Fold("task-1").usage_read in states


def test_the_note_says_the_gateway_reported_none_when_the_read_was_answered(
    stub_gateway: _StubGatewayServer,
) -> None:
    """A door that answers the usage read about the task and sends no usage:
    the buckets are null because the gateway reported none."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "all quiet")
    stub_gateway.probe_child_addressees = []

    result = KubeAgentsHarness().run("watch it")

    assert result.tokens["total"] is None
    assert result.metadata["tokens_note"] == null_note(inject.USAGE_READ_ANSWERED)


def test_the_note_gives_the_cause_when_the_usage_has_no_readable_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A usage object whose counts cannot be read leaves the buckets null, so
    the note gives the cause there too. A fold with a count gets no cause."""
    fold = usage_read_fold(monkeypatch, lambda *a, **k: probe_body(usage={"durationMs": 9000}))

    assert fold.usage == {"input": None, "output": None}
    assert harness._inject_tokens_note(fold) == null_note(inject.USAGE_READ_ANSWERED)

    fold = usage_read_fold(monkeypatch, lambda *a, **k: probe_body(usage=USAGE))
    assert harness._inject_tokens_note(fold) == harness._INJECT_TOKENS_NOTE


def test_the_note_says_the_read_was_skipped_past_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """A terminal that arrives with the wait's deadline already passed gets
    no usage read, and the note says the read was skipped."""
    asked: list[str] = []
    fold = usage_read_fold(monkeypatch, lambda url, *a, **k: asked.append(url) or {}, budget=0)

    assert asked == [] and fold.usage is None
    assert fold.usage_read == inject.USAGE_READ_SKIPPED
    assert harness._inject_tokens_note(fold) == null_note(inject.USAGE_READ_SKIPPED)


def test_the_note_says_the_read_failed_when_it_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    """A usage read the door did not answer leaves the buckets null, and the
    note says the read failed and not that the gateway reported none."""
    def refused(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise inject.InjectUnavailable("the door is restarting")

    fold = usage_read_fold(monkeypatch, refused)

    assert fold.usage is None
    assert harness._inject_tokens_note(fold) == null_note(inject.USAGE_READ_FAILED)


def test_the_note_says_the_answer_did_not_cover_the_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """An answer about another task says nothing of this one's usage."""
    fold = usage_read_fold(monkeypatch, lambda *a, **k: probe_body(taskId="task-2", usage=USAGE))

    assert fold.usage is None
    assert harness._inject_tokens_note(fold) == null_note(inject.USAGE_READ_UNANSWERED)


def test_a_failed_second_read_does_not_replace_the_doors_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """A partial answer with no front door usage is read once more. When
    that read fails, the cause stays the door's answer: it reported none."""
    replies = [probe_body(childUsage={"inputTokens": 900, "outputTokens": 90}, usagePartial=True)]

    def once(*args: Any, **kwargs: Any) -> dict[str, Any]:
        if not replies:
            raise inject.InjectUnavailable("the door is restarting")
        return replies.pop(0)

    fold = usage_read_fold(monkeypatch, once)

    assert fold.usage is None and fold.usage_partial
    assert harness._inject_tokens_note(fold) == (
        null_note(inject.USAGE_READ_ANSWERED) + harness._INJECT_TOKENS_PARTIAL_NOTE
    )


def test_the_note_says_the_cancel_was_not_confirmed_on_a_graded_timeout(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A graded timeout whose cancel no terminal confirmed inside the settle
    has no terminal to read usage after, and the note says so."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")
    monkeypatch.setattr(inject, "CANCEL_SETTLE_SECONDS", 0.5)

    result = KubeAgentsHarness().run("take your time")

    assert result.metadata["terminal_state"] is None
    assert result.metadata["tokens_note"] == null_note(inject.USAGE_READ_CANCEL_UNCONFIRMED)


def test_the_note_takes_the_settles_cause_when_the_cancel_was_confirmed(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirmed cancel is followed by a usage read; when the door answers
    it with no usage, that is the cause, not the cancel."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.on_cancel = [
        entry(5, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="canceled",
              source=inject.TERMINAL_SOURCE_EXECUTOR, reason="reason: canceled-by-request"),
    ]
    stub_gateway.probe_child_addressees = []
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert result.metadata["terminal_state"] == "canceled"
    assert result.metadata["tokens_note"] == null_note(inject.USAGE_READ_ANSWERED)


def test_the_note_says_no_read_was_made_when_the_wait_had_no_terminal(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A timeout with a stop already pending sends no cancel, so nothing
    settles and no usage read is made."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.probe_detached = True
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert not stub_gateway.cancels
    assert result.metadata["tokens_note"] == null_note(inject.USAGE_READ_NOT_MADE)


def test_usage_with_no_readable_count_leaves_the_buckets_null() -> None:
    """A usage carrying only a duration, or counts this side cannot read,
    is no token count: the buckets stay null rather than reading zero."""
    for raw in ({"durationMs": 500}, {"inputTokens": "many", "outputTokens": -3}):
        probe = inject.Probe.from_body(probe_body(usage=raw))
        assert probe is not None and probe.usage == {"input": None, "output": None}
        assert all(v is None for v in harness._inject_tokens(probe.usage).values())
    assert harness._inject_tokens({"input": 1200, "output": None})["total"] == 1200


# --- The front door's web search count, from the same usage object
# (``webSearches``). It is a field of its own on the probe and the fold, so
# the two token buckets stay as they are. Only a count of one or more is a
# count, and only a turn with one gets the harness's entry.


@pytest.mark.parametrize("value, count", [(3, 3), (1, 1), (2.7, 2)], ids=["three", "one", "float"])
def test_a_web_search_count_of_one_or_more_is_read(value: Any, count: int) -> None:
    """By the rule of the token counts: a float of one or more by its floor."""
    probe = inject.Probe.from_body(probe_body(usage={**USAGE, "webSearches": value}))
    assert probe is not None and probe.web_searches == count
    assert probe.usage == {"input": 1500, "output": 200}


@pytest.mark.parametrize(
    "body",
    [
        probe_body(),
        probe_body(usage="none"),
        probe_body(childUsage={**USAGE, "webSearches": 3}),
        probe_body(usage=USAGE),
        *(
            probe_body(usage={**USAGE, "webSearches": value})
            for value in (0, None, True, False, "3", "", -1, -0.5, 0.0, 0.5, float("nan"), float("inf"), [3], {"count": 3})
        ),
    ],
    ids=["no-usage", "usage-no-object", "child-usage-only", "no-key", "zero", "null", "true", "false", "text",
         "empty-text", "negative", "negative-float", "float-zero", "fraction", "nan", "infinity", "list", "object"],
)
def test_every_other_web_search_input_gives_no_count(body: dict[str, Any]) -> None:
    probe = inject.Probe.from_body(body)
    assert probe is not None and probe.web_searches is None


def test_a_partial_usage_with_a_count_gives_no_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """The door could not read a link, so the sum may be short of a turn."""
    fold = usage_read_fold(
        monkeypatch, lambda *a, **k: probe_body(usage={**USAGE, "webSearches": 4}, usagePartial=True)
    )

    assert fold.usage_partial and fold.web_searches == 4
    assert harness.web_searches.entry("task-1", fold) is None


def test_a_full_second_answer_replaces_a_partial_web_search_count(monkeypatch: pytest.MonkeyPatch) -> None:
    replies = [
        probe_body(usage={**USAGE, "webSearches": 1}, usagePartial=True),
        probe_body(usage={**USAGE, "webSearches": 3}),
    ]
    fold = usage_read_fold(monkeypatch, lambda *a, **k: replies.pop(0))

    assert not fold.usage_partial and fold.web_searches == 3


def test_a_run_with_a_count_writes_one_web_search_entry(stub_gateway: _StubGatewayServer) -> None:
    """One entry on the record of a run whose usage names a search: the count
    of the door's ``usage``, with the token buckets as before."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "all quiet")
    stub_gateway.probe_usage = {**USAGE, "webSearches": 2}

    result = KubeAgentsHarness().run("watch it")

    assert [e for e in result.trajectory if e["name"] == harness.web_searches.ENTRY] == [
        {"name": "harness_web_searches", "args": {"count": 2}, "result": {"task": stub_gateway.task_id},
         "status": "completed"}
    ]
    assert (result.tokens["input"], result.tokens["output"], result.tokens["total"]) == (1500, 200, 1700)


def test_a_run_with_no_count_writes_no_web_search_entry(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A usage with no ``webSearches`` key, what a build with no count sends:
    no entry of the name, and the record's trajectory is the one of the same
    run with the reader absent."""
    stub_gateway.probe_usage = USAGE

    def run() -> list[dict[str, Any]]:
        stub_gateway.entries = completed_transcript(stub_gateway.task_id, "all quiet")
        return KubeAgentsHarness().run("watch it").trajectory

    with_reader = run()
    monkeypatch.setattr(harness.web_searches, "entry", lambda task_id, fold: None)
    without_reader = run()

    assert with_reader == without_reader
    assert harness.web_searches.ENTRY not in {e["name"] for e in with_reader}


def test_a_timeouts_cancel_settle_carries_the_web_search_count_onto_the_record(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count moves with the usage it came from, from the settle's fold."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.on_cancel = [
        entry(5, inject.ENTRY_POST, text="cancel sent", messageId="inj-5"),
        entry(6, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="canceled",
              source=inject.TERMINAL_SOURCE_EXECUTOR, reason="reason: canceled-by-request"),
    ]
    stub_gateway.probe_usage = {**USAGE, "webSearches": 2}
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert result.metadata["terminal_state"] == "canceled"
    assert [e["args"] for e in result.trajectory if e["name"] == harness.web_searches.ENTRY] == [{"count": 2}]


def test_usage_is_read_once_after_the_terminal_and_asks_for_the_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The per-poll probe carries no usage; once the relay's terminal ends the
    wait, one probed read asks the door for the chain's sum
    (``usage=chain``) and the fold takes it from that read alone."""
    task = inject.InjectTask(base_url="http://127.0.0.1:1", conversation="c", prompt="p", token="t")
    monkeypatch.setattr(inject, "POLL_PAUSE_SECONDS", 0.0)
    polls = iter([
        {
            "entries": running_transcript("task-1"),
            "lastSeq": 3,
            "probe": {"active": True, "taskId": "task-1", "executorState": "working"},
        },
        {
            "entries": [
                entry(4, inject.ENTRY_POST, text="done", messageId=RESULT_ID),
                entry(5, inject.ENTRY_TERMINAL, taskId="task-1", state="completed",
                      source=inject.TERMINAL_SOURCE_EXECUTOR),
            ],
            "lastSeq": 5,
            "probe": {"active": True, "taskId": "task-1", "executorState": "working"},
        },
    ])
    monkeypatch.setattr(task, "_poll", lambda *args, **kwargs: next(polls))
    asked: list[str] = []

    def request(url: str, timeout: float, token: str, payload: Any = None) -> dict[str, Any]:
        asked.append(url)
        return probe_body(final=True, executorState="completed", usage=USAGE)

    monkeypatch.setattr(inject, "_request", request)
    exchange = task.await_terminal("task-1", deadline=time.monotonic() + 30)
    assert exchange.outcome == inject.OUTCOME_TERMINAL
    assert exchange.fold.usage == {"input": 1500, "output": 200}
    assert len(asked) == 1
    query = parse_qs(urlparse(asked[0]).query)
    assert query[inject.USAGE_PARAM] == [inject.USAGE_CHAIN]
    assert query[inject.PROBE_PARAM] == ["1"] and query["task"] == ["task-1"] and query["after"] == ["5"]


def test_the_inject_total_adds_the_workers_as_the_api_lanes_does(
    api_executor: _StubGatewayServer,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``total`` is the front door plus its workers on both lanes: the
    workers' total joins the front door's, while ``input`` and ``output``
    stay the front door's own and ``front_door`` keeps its buckets."""
    api_executor.probe_usage = USAGE
    build_session_store(tmp_path, created=[CARD_A])
    set_card(tmp_path, CARD_A, "done", result="all 3 clusters healthy")
    monkeypatch.setattr(harness, "_agent_shell", local_shell(tmp_path, monkeypatch))
    _capture_one_worker_call(monkeypatch)

    result = KubeAgentsHarness().run("check the fleet")

    assert not result.errors, result.errors
    assert result.tokens["workers"]["total"] == 12
    assert (result.tokens["input"], result.tokens["output"]) == (1500, 200)
    assert result.tokens["total"] == 1712
    assert result.tokens["front_door"]["total"] == 1700


def test_the_workers_total_folds_only_into_a_counted_total() -> None:
    """``front_door`` is written whenever there is a ``workers`` object, as on
    the api path. The workers' total joins a counted total; with no chain
    usage the total stays null, so the scorer's liveness rung reads the
    task's terminal rather than passing on the workers' spend alone."""
    tokens = harness._inject_tokens({"input": 1500, "output": 200}, {"input": 900, "output": 90})
    tokens["workers"] = {"total": 12}
    harness._fold_worker_total(tokens)
    assert tokens["total"] == 1500 + 200 + 990 + 12
    assert tokens["front_door"]["total"] == 1700 and tokens["front_door"]["input"] == 1500

    tokens = harness._inject_tokens(None)
    tokens["workers"] = {"total": 12}
    harness._fold_worker_total(tokens)
    assert tokens["total"] is None and tokens["front_door"]["total"] is None

    tokens = harness._inject_tokens(None)
    tokens["workers"] = None
    harness._fold_worker_total(tokens)
    assert "front_door" not in tokens


def test_no_usage_read_follows_a_terminal_past_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The usage read after a relay terminal is made only inside the wait's
    deadline: a run already late spends no more time on it, and its counts
    stay unknown."""
    task = inject.InjectTask(base_url="http://127.0.0.1:1", conversation="c", prompt="p", token="t")
    monkeypatch.setattr(inject, "POLL_PAUSE_SECONDS", 0.0)
    relay_terminal = {
        "entries": [
            *running_transcript("task-1"),
            entry(4, inject.ENTRY_POST, text="done", messageId=RESULT_ID),
            entry(5, inject.ENTRY_TERMINAL, taskId="task-1", state="completed",
                  source=inject.TERMINAL_SOURCE_EXECUTOR),
        ],
        "lastSeq": 5,
        "probe": {"active": True, "taskId": "task-1", "executorState": "working"},
    }

    def late(task_id: str, after: int, budget: float, *, probe: bool = True) -> dict[str, Any]:
        time.sleep(0.3)
        return relay_terminal

    asked: list[str] = []
    monkeypatch.setattr(task, "_poll", late)
    monkeypatch.setattr(inject, "_request", lambda url, *args, **kwargs: asked.append(url) or {})
    exchange = task.await_terminal("task-1", deadline=time.monotonic() + 0.1)
    assert exchange.outcome == inject.OUTCOME_TERMINAL
    assert exchange.fold.usage is None
    assert asked == []


def test_a_timeouts_cancel_settle_carries_the_usage_onto_the_record(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A graded timeout has no terminal to read usage after, so its counts
    come from the cancel's settle: the read after the terminal it confirmed.
    The record takes them with the terminal, a turn that finished between
    the deadline and the cancel included, rather than leaving them on the
    settle's fold."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    stub_gateway.on_cancel = [
        entry(5, inject.ENTRY_POST, text="🛑 cancel sent", messageId="inj-5"),
        entry(6, inject.ENTRY_TERMINAL, taskId=stub_gateway.task_id, state="canceled",
              source=inject.TERMINAL_SOURCE_EXECUTOR, reason="reason: canceled-by-request"),
    ]
    stub_gateway.probe_usage = USAGE
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    result = KubeAgentsHarness().run("take your time")

    assert result.metadata["terminal_state"] == "canceled"
    assert (result.tokens["input"], result.tokens["output"], result.tokens["total"]) == (1500, 200, 1700)



def test_the_chains_children_count_apart_and_join_the_total(stub_gateway: _StubGatewayServer) -> None:
    """The chain's child tasks (the platform router that files the cards,
    the api transport's front door) are a tier of their own: ``children``
    holds their buckets and ``total`` adds them to the front door's."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "all quiet")
    stub_gateway.probe_usage = USAGE
    stub_gateway.probe_child_usage = {"inputTokens": 900, "outputTokens": 90}

    result = KubeAgentsHarness().run("watch it")

    assert (result.tokens["input"], result.tokens["output"]) == (1500, 200)
    assert result.tokens["children"] == {"input": 900, "output": 90, "total": 990}
    assert result.tokens["total"] == 2690
    assert "usage_partial" not in result.tokens


def test_the_chains_addressees_reach_the_record_and_the_transcript(stub_gateway: _StubGatewayServer) -> None:
    """The read after the terminal names whom the chain delegated to; the
    record's metadata and the verifiers' transcript carry it as given."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "the tse agent found it")
    stub_gateway.probe_child_addressees = ["tse", "platform"]

    result = KubeAgentsHarness().run("/session ask the tse agent")

    assert result.metadata["child_addressees"] == ["tse", "platform"]
    snap = transcript.get()
    assert snap is not None and snap.child_addressees == ["tse", "platform"]


def test_the_chains_child_count_reaches_the_record_and_the_transcript(stub_gateway: _StubGatewayServer) -> None:
    """The read after the terminal counts the chain's children beside the
    addressees, a repeated addressee counted each time; the record's
    metadata and the verifiers' transcript carry the count as given."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "the fleet is green")
    stub_gateway.probe_child_addressees = ["platform"]
    stub_gateway.probe_child_count = 2

    result = KubeAgentsHarness().run("/session how is the fleet?")

    assert result.metadata["child_addressees"] == ["platform"]
    assert result.metadata["child_count"] == 2
    snap = transcript.get()
    assert snap is not None and snap.child_count == 2


def test_a_door_without_the_count_field_reads_as_cannot_say(stub_gateway: _StubGatewayServer) -> None:
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")
    stub_gateway.probe_child_addressees = []

    result = KubeAgentsHarness().run("watch it")

    assert result.metadata["child_count"] is None
    snap = transcript.get()
    assert snap is not None and snap.child_addressees == [] and snap.child_count is None


def test_a_door_without_the_addressees_field_reads_as_cannot_say(stub_gateway: _StubGatewayServer) -> None:
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    result = KubeAgentsHarness().run("watch it")

    assert result.metadata["child_addressees"] is None
    snap = transcript.get()
    assert snap is not None and snap.child_addressees is None


def test_the_addressees_a_poll_carried_survive_a_read_after_the_terminal_that_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The door sends childAddressees on every read; a poll's copy is kept,
    so the deadline or a transient error on the read after the terminal
    doesn't lose whom the chain delegated to."""
    task = inject.InjectTask(base_url="http://127.0.0.1:1", conversation="c", prompt="p", token="t")
    monkeypatch.setattr(inject, "POLL_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(task, "_poll", lambda *args, **kwargs: {
        "entries": completed_transcript("task-1", "done"),
        "lastSeq": 6,
        "probe": {"active": False, "taskId": "task-1", "final": True, "executorState": "completed",
                  "childAddressees": ["tse"]},
    })

    def unavailable(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise inject.InjectUnavailable("the door is restarting")

    monkeypatch.setattr(inject, "_request", unavailable)
    exchange = task.await_terminal("task-1", deadline=time.monotonic() + 30)
    assert exchange.fold.child_addressees == ["tse"]


def test_the_count_a_poll_carried_survives_a_read_after_the_terminal_that_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """childCount rides every read like childAddressees, and a poll's copy is
    kept the same way when the read after the terminal fails."""
    task = inject.InjectTask(base_url="http://127.0.0.1:1", conversation="c", prompt="p", token="t")
    monkeypatch.setattr(inject, "POLL_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(task, "_poll", lambda *args, **kwargs: {
        "entries": completed_transcript("task-1", "done"),
        "lastSeq": 6,
        "probe": {"active": False, "taskId": "task-1", "final": True, "executorState": "completed",
                  "childAddressees": ["platform"], "childCount": 3},
    })

    def unavailable(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise inject.InjectUnavailable("the door is restarting")

    monkeypatch.setattr(inject, "_request", unavailable)
    exchange = task.await_terminal("task-1", deadline=time.monotonic() + 30)
    assert exchange.fold.child_count == 3


def test_the_addressees_field_parses_none_from_cannot_say() -> None:
    def parsed(value: Any) -> list[str] | None:
        probe = inject.Probe.from_body({"probe": {"active": False, "taskId": "t", "childAddressees": value}})
        assert probe is not None
        return probe.child_addressees

    assert parsed([]) == []
    assert parsed(["tse"]) == ["tse"]
    assert parsed(None) is None
    assert parsed("tse") is None
    assert parsed(["tse", 3]) is None
    assert inject.Probe.from_body({"probe": {"active": False}}).child_addressees is None


def test_the_count_field_parses_none_from_cannot_say() -> None:
    """A malformed count is "can't say", never zero: zero would vouch for a
    chain that delegated nothing."""
    def parsed(value: Any) -> int | None:
        probe = inject.Probe.from_body({"probe": {"active": False, "taskId": "t", "childCount": value}})
        assert probe is not None
        return probe.child_count

    assert parsed(0) == 0
    assert parsed(3) == 3
    assert parsed(None) is None
    assert parsed(-1) is None
    assert parsed(True) is None
    assert parsed(False) is None
    assert parsed(2.0) is None
    assert parsed("2") is None
    assert parsed([2]) is None
    assert inject.Probe.from_body({"probe": {"active": False}}).child_count is None


def test_a_partial_usage_is_read_again_and_marked_when_it_stays_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A door that could not read a link marks its answer partial. The fold
    keeps it but reads once more; a full answer replaces it, and one still
    partial is marked on the record's tokens and its note."""
    def finished(answers: list[dict[str, Any]]) -> inject.Fold:
        task = inject.InjectTask(base_url="http://127.0.0.1:1", conversation="c", prompt="p", token="t")
        monkeypatch.setattr(inject, "POLL_PAUSE_SECONDS", 0.0)
        monkeypatch.setattr(task, "_poll", lambda *args, **kwargs: {
            "entries": completed_transcript("task-1", "done"),
            "lastSeq": 6,
            "probe": {"active": False, "taskId": "task-1", "final": True, "executorState": "completed"},
        })
        replies = list(answers)
        monkeypatch.setattr(inject, "_request", lambda *args, **kwargs: replies.pop(0))
        exchange = task.await_terminal("task-1", deadline=time.monotonic() + 30)
        assert replies == []
        return exchange.fold

    partial = probe_body(usage={"inputTokens": 1000, "outputTokens": 100}, usagePartial=True)
    full = probe_body(usage=USAGE)
    fold = finished([partial, full])
    assert fold.usage == {"input": 1500, "output": 200} and not fold.usage_partial

    fold = finished([partial, partial])
    assert fold.usage == {"input": 1000, "output": 100} and fold.usage_partial
    tokens = harness._inject_tokens(fold.usage, fold.child_usage, fold.usage_partial)
    assert tokens["total"] == 1100 and tokens["usage_partial"] is True
    result = harness._inject_result(
        inject.Exchange(fold, inject.OUTCOME_TERMINAL, "c", "task-1", None), {}
    )
    assert result.tokens["usage_partial"] is True
    assert result.metadata["tokens_note"].endswith(harness._INJECT_TOKENS_PARTIAL_NOTE)


def test_status_turns_sum_the_tiers_and_the_flag() -> None:
    """The delegation wait adds each status turn's tokens into the run's, so
    the children tier sums bucket by bucket and the partial flag is set by
    any turn."""
    base = harness._inject_tokens({"input": 10, "output": 1}, {"input": 5, "output": 1})
    turn = harness._inject_tokens({"input": 20, "output": 2}, {"input": 7, "output": 1}, partial=True)
    harness._sum_tokens(base, turn)
    assert (base["input"], base["output"], base["total"]) == (30, 3, 47)
    assert base["children"] == {"input": 12, "output": 2, "total": 14}
    assert base["usage_partial"] is True


def test_usage_is_read_after_a_terminal_adopted_off_the_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the relay never posts the terminal the stream shows, the fold is
    adopted off the stream (``OUTCOME_STREAM_TERMINAL``), and the usage read
    follows that terminal the same as a relay-posted one."""
    task = inject.InjectTask(base_url="http://127.0.0.1:1", conversation="c", prompt="p", token="t")
    monkeypatch.setattr(inject, "POLL_PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(inject, "FINISHED_SETTLE_SECONDS", 0.05)
    stream_final = {
        "entries": running_transcript("task-1"),
        "lastSeq": 3,
        "probe": {"active": True, "taskId": "task-1", "final": True, "executorState": "completed",
                  "terminalSource": inject.TERMINAL_SOURCE_EXECUTOR, "result": "done"},
    }
    monkeypatch.setattr(
        task, "_poll",
        lambda task_id, after, budget, *, probe=True: stream_final if probe else {**stream_final, "entries": [], "probe": None},
    )
    monkeypatch.setattr(inject, "_request", lambda *args, **kwargs: probe_body(usage=USAGE))
    exchange = task.await_terminal("task-1", deadline=time.monotonic() + 30)
    assert exchange.outcome == inject.OUTCOME_STREAM_TERMINAL
    assert exchange.fold.usage == {"input": 1500, "output": 200}


def test_a_cancel_settle_adopted_off_the_stream_still_carries_the_usage(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settle carries its usage onto the record whichever way it learned
    the terminal: here the relay never posted it and the settle adopted it
    off the stream, so the terminal is not copied, and the usage still is."""
    stub_gateway.entries = running_transcript(stub_gateway.task_id, "partial findings")
    monkeypatch.setenv("AGENT_INJECT_TIMEOUT", "2")

    def cancel(self: Any, task_id: str = "", *, settle: float | None = None) -> inject.Exchange:
        fold = inject.Fold(task_id)
        fold.mark_terminal("canceled", inject.TERMINAL_SOURCE_EXECUTOR, "reason: canceled-by-request")
        fold.usage = {"input": 1500, "output": 200}
        return inject.Exchange(fold, inject.OUTCOME_STREAM_TERMINAL, self.conversation, task_id, None)

    monkeypatch.setattr(inject.InjectTask, "cancel", cancel)

    result = KubeAgentsHarness().run("take your time")

    assert any("did not reach a terminal state" in e for e in result.errors)
    assert (result.tokens["input"], result.tokens["output"], result.tokens["total"]) == (1500, 200, 1700)


def test_a_profile_directive_addresses_the_opening_turn_to_that_profile(
    stub_gateway: _StubGatewayServer,
) -> None:
    """[bench:profile ...] sends the opening turn to the named profile with its
    parameters (#5945), and the directive itself never reaches the agent."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    KubeAgentsHarness().run(
        "[bench:profile name=cluster project=p1 location=us-east1 cluster=prod] what's failing in kube-system"
    )

    opening = stub_gateway.submissions[0]
    assert opening["profile"] == "cluster"
    assert opening["parameters"] == {"project": "p1", "location": "us-east1", "cluster": "prod"}
    assert opening["text"] == "what's failing in kube-system"


def test_a_profile_directive_with_intent_confirm_submits_a_structured_confirm(
    stub_gateway: _StubGatewayServer,
) -> None:
    """intent=confirm goes on the opening submit as the door's intent, and is
    neither a parameter nor text the agent reads."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    KubeAgentsHarness().run("[bench:profile name=cluster intent=confirm project=p1] open the pull request")

    opening = stub_gateway.submissions[0]
    assert opening["intent"] == inject.INTENT_CONFIRM
    assert opening["parameters"] == {"project": "p1"}
    assert opening["text"] == "open the pull request"


def test_then_confirm_offer_confirms_the_live_offer_the_read_route_reports(
    stub_gateway: _StubGatewayServer,
) -> None:
    """then=confirm-offer (#4429): the ask goes unconfirmed, then a confirm
    naming the offer id the read route reports goes on the same conversation
    to the same profile with the same parameters, and the run carries the
    offer entry between the two turns."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")
    stub_gateway.probe_offer_id = "0f" * 16

    result = KubeAgentsHarness().run(
        "[bench:profile name=cluster then=confirm-offer project=p1 location=us-east1 cluster=prod] fix the PDB"
    )

    opening, confirm = stub_gateway.submissions
    params = {"project": "p1", "location": "us-east1", "cluster": "prod"}
    assert opening["profile"] == "cluster" and opening["parameters"] == params
    assert opening["text"] == "fix the PDB"
    assert inject.INTENT_FIELD not in opening and inject.OFFER_ID_FIELD not in opening
    # The door's own spelling of the same key (``inject:``-prefixed), as a
    # pushed report's reply sends it.
    assert confirm["conversation"].removeprefix("inject:") == opening["conversation"]
    assert confirm["profile"] == "cluster" and confirm["parameters"] == params
    assert confirm[inject.INTENT_FIELD] == inject.INTENT_CONFIRM
    assert confirm[inject.OFFER_ID_FIELD] == "0f" * 16
    assert confirm["messageId"] == opening["messageId"] + harness._OFFER_CONFIRM_SUFFIX
    entries = [e for e in result.trajectory if e.get("name") == profile_hook.OFFER_ENTRY]
    assert len(entries) == 1 and entries[0]["status"] == "completed"
    assert entries[0]["args"]["offer_id"] == "0f" * 16
    assert result.metadata["offer_confirm"]["offer_id"] == "0f" * 16


def test_then_confirm_offer_with_no_live_offer_sends_no_confirm(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply that made no offer: the read route shows none, no confirm goes,
    and the offer entry is in error, so the case's check on it fails."""
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")
    monkeypatch.setattr(harness, "_OFFER_READ_SECONDS", 0.0)

    result = KubeAgentsHarness().run(
        "[bench:profile name=cluster then=confirm-offer project=p1] fix the PDB"
    )

    assert len(stub_gateway.submissions) == 1
    entries = [e for e in result.trajectory if e.get("name") == profile_hook.OFFER_ENTRY]
    assert len(entries) == 1 and entries[0]["status"] == "error"
    assert any("no live offer" in e for e in result.errors)


def _offer_opening() -> Any:
    from devops_bench.agents import AgentResult

    return AgentResult(
        output="here is the patch", trajectory=[], tokens={}, errors=[],
        metadata={"final_message": "here is the patch", "task_id": "task-1", "run_id": "r", "case_id": "c",
                  "repetition": "1"},
    )


@pytest.mark.parametrize(
    ("terminal", "outcome", "infrastructure"),
    [
        pytest.param("failed", inject.OUTCOME_TERMINAL, False, id="an opening that failed"),
        pytest.param(inject.STATE_COMPLETED, inject.OUTCOME_STREAM_TERMINAL, True, id="read off the stream"),
    ],
)
def test_then_confirm_offer_reads_no_offer_after_an_opening_it_cannot_confirm(
    monkeypatch: pytest.MonkeyPatch, terminal: str, outcome: str, infrastructure: bool
) -> None:
    """An opening an executor ended other than completed is the run as it
    stands, with the offer entry in error; a completed one whose record the
    relay may still hold is infrastructure. Neither reads the offer or sends a
    confirm."""
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_execute_inject", lambda self, prompt, **kw: pytest.fail("a confirm was sent")
    )

    class NoRead:
        def live_offer(self) -> Any:
            raise AssertionError("the offer was read")

    fold = inject.Fold("task-1")
    fold.mark_terminal(terminal, inject.TERMINAL_SOURCE_EXECUTOR, "")
    exchange = inject.Exchange(fold, outcome, "c", "task-1", None)
    target = profile_hook.parse("[bench:profile name=cluster then=confirm-offer project=p1] fix it")
    got = harness.KubeAgentsHarness()._confirm_live_offer(_offer_opening(), exchange, NoRead(), target)
    assert (got.metadata.get(pushed_report.INFRA_FAILURE_KEY) is not None) == infrastructure
    if not infrastructure:
        assert [e["status"] for e in got.trajectory if e["name"] == profile_hook.OFFER_ENTRY] == ["error"]


class _OfferReads:
    """A task whose live-offer reads answer in turn from ``probes``, the last
    one repeating."""

    def __init__(self, probes: list[Any]) -> None:
        self.probes = probes
        self.reads = 0

    def live_offer(self) -> Any:
        probe = self.probes[min(self.reads, len(self.probes) - 1)]
        self.reads += 1
        return probe


def _offer_exchange() -> Any:
    fold = inject.Fold("task-1")
    fold.mark_terminal(inject.STATE_COMPLETED, inject.TERMINAL_SOURCE_EXECUTOR, "")
    return inject.Exchange(fold, inject.OUTCOME_TERMINAL, "c", "task-1", None)


def _confirm_turn() -> Any:
    from devops_bench.agents import AgentResult

    return AgentResult(
        output="opened the pull request", trajectory=[], tokens={}, errors=[],
        metadata={"final_message": "opened the pull request", "task_id": "task-2", "run_id": "r", "case_id": "c",
                  "repetition": "1"},
    )


@pytest.mark.parametrize(
    "probe",
    [
        pytest.param(None, id="an answer with no probe"),
        pytest.param(inject.Probe.from_body({"probe": {"error": "record read failed"}}), id="a probe that could not look"),
    ],
)
def test_then_confirm_offer_is_infrastructure_when_the_read_route_cannot_look(
    monkeypatch: pytest.MonkeyPatch, probe: Any
) -> None:
    """A read that saw nothing doesn't say the reply made no offer: the run is
    infrastructure, not the agent's failure, and no confirm goes."""
    monkeypatch.setattr(harness, "_inject_door_access", lambda: ("http://x", "t", lambda *a, **k: None))
    monkeypatch.setattr(
        harness.KubeAgentsHarness, "_send_follow_up_turn", lambda self, *a, **k: pytest.fail("a confirm was sent")
    )
    target = profile_hook.parse("[bench:profile name=cluster then=confirm-offer project=p1] fix it")
    got = harness.KubeAgentsHarness()._confirm_live_offer(
        _offer_opening(), _offer_exchange(), _OfferReads([probe]), target, read_seconds=0.0, poll_seconds=0.0
    )
    assert got.metadata.get(pushed_report.INFRA_FAILURE_KEY) is not None
    assert not [e for e in got.trajectory if e.get("name") == profile_hook.OFFER_ENTRY]


def test_then_confirm_offer_waits_for_an_offer_and_grades_the_confirms_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read route is read until it shows an offer, which here is the third
    read, and the run is graded on the confirm's turn, not the opening's."""
    monkeypatch.setattr(harness, "_inject_door_access", lambda: ("http://x", "t", lambda *a, **k: None))
    sent: list[Any] = []

    def follow_up(self: Any, opening: Any, conversation: str, *args: Any, **kwargs: Any) -> Any:
        sent.append(kwargs["confirm_offer"])
        return _confirm_turn(), None

    monkeypatch.setattr(harness.KubeAgentsHarness, "_send_follow_up_turn", follow_up)
    none = inject.Probe.from_body({"probe": {}})
    offer = inject.Probe.from_body({"probe": {inject.PROBE_OFFER_ID_KEY: "ab" * 16}})
    reads = _OfferReads([none, none, offer])
    target = profile_hook.parse("[bench:profile name=cluster then=confirm-offer project=p1] fix it")
    got = harness.KubeAgentsHarness()._confirm_live_offer(
        _offer_opening(), _offer_exchange(), reads, target, read_seconds=30.0, poll_seconds=0.0
    )
    assert reads.reads == 3
    assert sent == [(target, "ab" * 16)]
    assert got.output == "opened the pull request"
    assert got.metadata["offer_confirm"]["opening_final_message"] == "here is the patch"
    assert [e["status"] for e in got.trajectory if e.get("name") == profile_hook.OFFER_ENTRY] == ["completed"]


def test_an_offer_id_goes_only_with_the_confirm_intent() -> None:
    with pytest.raises(ValueError, match="offerId"):
        inject.InjectTask(base_url="http://x", conversation="c", prompt="p", token="t", offer_id="0f" * 16)


def test_the_probe_reads_the_live_offer() -> None:
    assert inject.Probe.from_body({"probe": {inject.PROBE_OFFER_ID_KEY: "ab" * 16}}).offer_id == "ab" * 16
    assert inject.Probe.from_body({"probe": {}}).offer_id == ""


def test_a_profile_directive_without_intent_sends_no_intent(stub_gateway: _StubGatewayServer) -> None:
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    KubeAgentsHarness().run("[bench:profile name=cluster project=p1] look at it")

    assert "intent" not in stub_gateway.submissions[0]


def test_a_prompt_without_the_directive_sends_no_profile(stub_gateway: _StubGatewayServer) -> None:
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "done")

    KubeAgentsHarness().run("what's failing in kube-system")

    assert "profile" not in stub_gateway.submissions[0]
    assert "parameters" not in stub_gateway.submissions[0]
    assert "intent" not in stub_gateway.submissions[0]


def test_a_malformed_profile_directive_errors_and_sends_nothing(stub_gateway: _StubGatewayServer) -> None:
    result = KubeAgentsHarness().run("[bench:profile project=p1] no name given")

    assert result.errors and "name= is required" in result.errors[0]
    assert stub_gateway.submissions == []


def test_the_api_transport_refuses_a_profile_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the inject door can address a profile; over api the directive would
    reach the agent as text and be graded, so the run errors instead."""
    monkeypatch.setenv("AGENT_TRANSPORT", harness.TRANSPORT_API)
    result = KubeAgentsHarness().run("[bench:profile name=cluster project=p1 location=l cluster=c] ask")
    assert result.errors and "needs AGENT_TRANSPORT=inject" in result.errors[0]


# ------------------------------------------------ the submit's intent


def _captured_payloads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any] | None]]:
    sent: list[tuple[str, dict[str, Any] | None]] = []

    def request(url: str, timeout: float, token: str, payload: dict[str, Any] | None = None, *a: Any, **k: Any) -> Any:
        sent.append((url, payload))
        return {"taskId": "t-1", "conversation": "inject:c"}

    monkeypatch.setattr(inject, "_request", request)
    return sent


def test_the_submit_carries_no_intent_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _captured_payloads(monkeypatch)
    inject.InjectTask(base_url="http://door", conversation="c", prompt="hi", token="tok").submit()
    (url, payload), = sent
    assert url.endswith(inject.INJECT_PATH)
    assert payload is not None and "intent" not in payload


def test_the_submit_carries_the_confirm_intent_only_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _captured_payloads(monkeypatch)
    task = inject.InjectTask(
        base_url="http://door", conversation="c", prompt="open the PR", token="tok",
        profile="cluster", parameters={"project": "p1"}, intent=inject.INTENT_CONFIRM,
    )
    task.submit()
    (_, payload), = sent
    assert payload == {
        "conversation": "c", "author": inject.DEFAULT_AUTHOR, "text": "open the PR",
        "profile": "cluster", "parameters": {"project": "p1"}, "intent": "confirm",
    }


@pytest.mark.parametrize("intent", ["cancel", "Confirm", "confirm ", "yes"])
def test_an_intent_the_door_does_not_take_is_refused_before_anything_is_sent(
    monkeypatch: pytest.MonkeyPatch, intent: str
) -> None:
    sent = _captured_payloads(monkeypatch)
    with pytest.raises(ValueError, match="inject intent"):
        inject.InjectTask(base_url="http://door", conversation="c", prompt="hi", token="tok", intent=intent)
    assert sent == []


def test_a_confirmed_tasks_cancel_carries_no_intent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The intent is the opening submit's alone: the cancel a stray run gets is
    not a confirm."""
    sent = _captured_payloads(monkeypatch)
    task = inject.InjectTask(
        base_url="http://door", conversation="c", prompt="open the PR", token="tok", intent=inject.INTENT_CONFIRM
    )
    task.submit()
    task.cancel(settle=0)
    cancels = [p for url, p in sent if url.endswith(inject.CANCEL_SUFFIX)]
    assert cancels and all(p is not None and "intent" not in p for p in cancels)


def test_a_turn_queued_at_the_session_cap_is_followed_to_its_answer(
    stub_gateway: _StubGatewayServer,
) -> None:
    """At the session cap the gateway queues the turn (#6882): the POST is
    answered with the queued refusal, and the task the turn starts once a
    worker frees lands on the same conversation, after the queued notice. The
    harness follows it there and grades its answer, as a chat user reads it in
    the thread, rather than calling a queued turn one that started nothing."""
    stub_gateway.accept_submissions = False
    stub_gateway.refusal_code = inject.REFUSAL_QUEUED
    stub_gateway.entries = [
        entry(1, inject.ENTRY_POST, text="⏳ **queued** — every session worker is busy", messageId="inj-q"),
        *[{**e, "seq": e["seq"] + 1} for e in completed_transcript(stub_gateway.task_id, "PINEAPPLE")],
    ]

    result = KubeAgentsHarness().run("/session reply with PINEAPPLE")

    assert not infra(result), result.errors
    assert result.output == "PINEAPPLE"
    assert result.metadata["task_id"] == stub_gateway.task_id
    assert len(stub_gateway.submissions) == 1


def test_a_queued_turn_given_up_on_is_taken_out_of_the_line(
    stub_gateway: _StubGatewayServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued turn whose task never appears inside the harness's backstop
    is infrastructure, and the harness takes it out of the gateway's line
    (a cancel naming no task), or the gateway would start it later with
    nobody watching."""
    monkeypatch.setattr(inject, "QUEUED_START_WAIT_SECONDS", 0.5)
    stub_gateway.accept_submissions = False
    stub_gateway.refusal_code = inject.REFUSAL_QUEUED
    stub_gateway.entries = [entry(1, inject.ENTRY_POST, text="⏳ **queued** — every session worker is busy", messageId="inj-q")]

    result = KubeAgentsHarness().run("/session reply with PINEAPPLE")

    assert infra(result)
    assert "did not start inside the line's bound" in result.errors[0]
    assert "took it out of the line" in result.errors[0]
    assert len(stub_gateway.cancels) == 1
    assert "taskId" not in stub_gateway.cancels[0]
    assert stub_gateway.cancels[0]["messageId"].endswith(inject.LEAVE_LINE_MESSAGE_ID_SUFFIX)


# ------------------------------------------------------------ chat entries

_ANSWER_CHAT = {"schema": "kube-agents.chat/v1", "headline": "The fleet is fine.", "choices": [{"text": "check pools", "next": True}]}


def test_the_answers_chat_message_is_the_chat_entry_its_text_falls_back_to() -> None:
    """A chat entry is kept apart from the posts, the reply is unchanged, and
    the answer's chat message is the entry tagged with this task (answerTo)."""
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_CHAT, text="The fleet is fine. All good.", chat=_ANSWER_CHAT, answerTo="task-one"))
    fold.apply(entry(3, inject.ENTRY_POST, text="The fleet is fine. All good.", messageId="inj-1"))
    assert fold.deliverable == "The fleet is fine. All good."
    assert fold.answer_chat == _ANSWER_CHAT
    assert fold.malformed == 0


def test_a_notice_beside_the_answer_is_not_the_answers_chat_message() -> None:
    notice = {"schema": "kube-agents.chat/v1", "headline": "Heads up."}
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_CHAT, text="The answer.", chat=_ANSWER_CHAT, answerTo="task-one"))
    fold.apply(entry(3, inject.ENTRY_POST, text="The answer.", messageId="inj-1"))
    # Not in the deliverable's text: a notice whose own text never posted.
    fold.apply(entry(4, inject.ENTRY_CHAT, text="Heads up: something else.", chat=notice))
    assert fold.answer_chat == _ANSWER_CHAT


def test_an_earlier_tasks_chat_message_is_not_this_answers() -> None:
    fold = inject.Fold("task-two")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_CHAT, text="same words", chat=_ANSWER_CHAT, answerTo="task-one"))
    fold.apply(entry(3, inject.ENTRY_POST, text="same words", messageId="inj-1"))
    fold.apply(entry(4, inject.ENTRY_TASK, taskId="task-two"))
    fold.apply(entry(5, inject.ENTRY_POST, text="same words", messageId="inj-2"))
    assert fold.deliverable == "same words"
    assert fold.answer_chat == {}


def test_an_answer_with_no_chat_entry_has_no_chat_message() -> None:
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_POST, text="plain text answer", messageId="inj-1"))
    assert fold.answer_chat == {}


def test_a_chat_entry_without_a_chat_object_is_malformed() -> None:
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_CHAT, text="x", chat="not an object"))
    assert fold.malformed == 1
    assert fold.chats == []


def test_an_adopted_stream_result_still_reads_its_tagged_chat_entry() -> None:
    """The answer posted, laid out, before the gateway restarted and lost
    the terminal: the stream's result is adopted, and the tagged entry is
    still the answer's layout."""
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_CHAT, text="answer", chat=_ANSWER_CHAT, answerTo="task-one"))
    fold.stream_result = "answer"
    assert fold.answer_chat == _ANSWER_CHAT


def test_an_adopted_stream_result_with_no_tagged_entry_has_no_chat_message() -> None:
    """The relay drew nothing, so nothing was laid out."""
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.stream_result = "answer"
    assert fold.answer_chat == {}


def test_the_answers_chat_message_reaches_the_record_and_the_transcript(stub_gateway: _StubGatewayServer) -> None:
    """The fold's answer_chat reaches the record's metadata and the
    verifiers' transcript, where reply_chat reads it."""
    tid = stub_gateway.task_id
    stub_gateway.entries = [
        entry(1, inject.ENTRY_TASK, taskId=tid),
        entry(2, inject.ENTRY_POST, text=PLACEHOLDER, messageId=PLACEHOLDER_ID),
        entry(3, inject.ENTRY_CHAT, text="the fleet is green", chat=_ANSWER_CHAT, answerTo=tid),
        entry(4, inject.ENTRY_POST, text="the fleet is green", messageId=RESULT_ID),
        entry(5, inject.ENTRY_EDIT, text="✅ **completed**", messageId=PLACEHOLDER_ID),
        entry(6, inject.ENTRY_TERMINAL, taskId=tid, state="completed", source=inject.TERMINAL_SOURCE_EXECUTOR),
    ]

    result = KubeAgentsHarness().run("/session how is the fleet?")

    assert result.metadata["answer_chat"] == _ANSWER_CHAT
    snap = transcript.get()
    assert snap is not None and snap.answer_chat == _ANSWER_CHAT


def test_an_answer_with_no_chat_entry_reaches_the_transcript_as_none_laid_out(stub_gateway: _StubGatewayServer) -> None:
    stub_gateway.entries = completed_transcript(stub_gateway.task_id, "the fleet is green")

    result = KubeAgentsHarness().run("/session how is the fleet?")

    assert result.metadata["answer_chat"] == {}
    snap = transcript.get()
    assert snap is not None and snap.answer_chat == {}


def test_a_split_answer_still_matches_its_chat_entry() -> None:
    """A long answer the gateway posts in pieces, a code fence closed and
    reopened at the cut (gateway/text.go, chatChunks), still reads its tagged
    chat entry: the tag, not the posts' text, names the answer's layout."""
    text = "payments-api is OOMKilled.\n\n```\nline one\nline two\n```\n\nRaise the limit."
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_POST, text="⏳ submitted…", messageId="inj-1"))
    fold.apply(entry(3, inject.ENTRY_CHAT, text=text, chat=_ANSWER_CHAT, answerTo="task-one"))
    fold.apply(entry(4, inject.ENTRY_POST, text="payments-api is OOMKilled.\n\n```\nline one\n```", messageId="inj-2"))
    fold.apply(entry(5, inject.ENTRY_POST, text="```\nline two\n```\n\nRaise the limit.", messageId="inj-3"))
    assert fold.answer_chat == _ANSWER_CHAT


def test_a_split_answer_does_not_fall_back_to_an_earlier_chat_entry() -> None:
    """An acknowledgement's chat entry earlier in the window is not the answer's."""
    ack = {"schema": "kube-agents.chat/v1", "headline": "Asking the cluster agent."}
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_CHAT, text="Asking the cluster agent.", chat=ack))
    fold.apply(entry(3, inject.ENTRY_POST, text="Asking the cluster agent.", messageId="inj-1"))
    fold.apply(entry(4, inject.ENTRY_CHAT, text="The answer.\n\n| a | b |\n|---|---|\n| 1 | 2 |", chat=_ANSWER_CHAT, answerTo="task-one"))
    fold.apply(entry(5, inject.ENTRY_POST, text="The answer.\n\n| a | b |\n|---|---|", messageId="inj-2"))
    fold.apply(entry(6, inject.ENTRY_POST, text="| a | b |\n|---|---|\n| 1 | 2 |", messageId="inj-3"))
    assert fold.answer_chat == _ANSWER_CHAT


def test_an_answer_the_door_rebuilt_cannot_say() -> None:
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_POST, text="the answer", messageId="inj-1", recovered=True))
    assert fold.answer_chat is None


def test_a_cut_past_a_tables_first_row_still_matches() -> None:
    """A table cut past its first row, its header repeated ahead of the rows
    after the cut (gateway/text.go, tableHeadAtCut), still reads the tagged
    chat entry."""
    text = "Three nodes are NotReady.\n\n| node | state |\n|---|---|\n| n1 | NotReady |\n| n2 | NotReady |\n| n3 | NotReady |"
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_CHAT, text=text, chat=_ANSWER_CHAT, answerTo="task-one"))
    fold.apply(entry(3, inject.ENTRY_POST, text="Three nodes are NotReady.\n\n| node | state |\n|---|---|\n| n1 | NotReady |\n| n2 | NotReady |", messageId="inj-1"))
    fold.apply(entry(4, inject.ENTRY_POST, text="| node | state |\n|---|---|\n| n3 | NotReady |", messageId="inj-2"))
    assert fold.answer_chat == _ANSWER_CHAT


def test_a_notice_posted_after_the_answer_does_not_hide_its_chat_message() -> None:
    """The relay posts a deferred notice or a steer shortfall after the answer,
    as text with no chat entry (gateway/relay.go, flushNotices)."""
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_CHAT, text="The answer.", chat=_ANSWER_CHAT, answerTo="task-one"))
    fold.apply(entry(3, inject.ENTRY_POST, text="The answer.", messageId="inj-1"))
    fold.apply(entry(4, inject.ENTRY_POST, text="ℹ️ One of your messages arrived too late to apply.", messageId="inj-2"))
    assert fold.answer_chat == _ANSWER_CHAT


def test_a_plain_final_answer_is_not_graded_with_an_earlier_layout() -> None:
    """A question, a notice or an earlier turn's answer laid out before a
    final answer posted as text alone is no answer's layout: their chat
    entries carry no answerTo, so the answer reads as having none."""
    question = {"schema": "kube-agents.chat/v1", "headline": "Which pool first?", "choices": [{"text": "pool-a"}, {"text": "pool-b"}]}
    fold = inject.Fold("task-one")
    fold.apply(entry(1, inject.ENTRY_TASK, taskId="task-one"))
    fold.apply(entry(2, inject.ENTRY_CHAT, text="Which pool first?", chat=question))
    fold.apply(entry(3, inject.ENTRY_POST, text="Which pool first?", messageId="inj-1"))
    fold.apply(entry(4, inject.ENTRY_POST, text="Drained pool-a; pool-b is next.", messageId="inj-2"))
    assert fold.answer_chat == {}


def test_a_probe_reads_the_route_and_the_session_pod_and_tells_absent_from_null():
    """The transport keeps "the door didn't say" (an older door) apart from
    "the door said null" (no task), and both apart from a name."""
    named = inject.Probe.from_body({"probe": {"route": "session", "sessionPod": "chat-warm-1"}})
    assert named.route == "session" and named.session_pod_reported and named.session_pod == "chat-warm-1"
    null = inject.Probe.from_body({"probe": {"route": "session", "sessionPod": None}})
    assert null.session_pod_reported and null.session_pod is None
    older = inject.Probe.from_body({"probe": {}})
    assert older.route == "" and not older.session_pod_reported


def _post_fold(posts: list[tuple[str, bool]]) -> inject.Fold:
    """A fold of one task's posts, each (text, continues)."""
    fold = inject.Fold("task-1")
    fold.apply({"seq": 1, "kind": inject.ENTRY_TASK, "taskId": "task-1"})
    for i, (text, continues) in enumerate(posts, start=2):
        entry: dict[str, Any] = {"seq": i, "kind": inject.ENTRY_POST, "text": text, "messageId": f"inj-{i}"}
        if continues:
            entry[inject.ENTRY_CONTINUES_FIELD] = True
        fold.apply(entry)
    return fold


def test_separate_messages_keep_their_line_break_in_the_shown_text() -> None:
    # #9076: a delegated child's answer ending on a line, then the session's
    # reply, are two messages, and the join keeps them on separate lines.
    fold = _post_fold([("seeded-d: cgroup-v2-runtime: none", False), ("Only seeded-b is blocked.", False)])
    assert fold.shown == "seeded-d: cgroup-v2-runtime: none\nOnly seeded-b is blocked."
    assert re.search(r"(?m)^seeded-d: cgroup-v2-runtime: none$", fold.shown)


def test_a_messages_chunks_rejoin_byte_for_byte() -> None:
    # The gateway cuts a long message at a line break (the next chunk opens on
    # it) or, with no break near the cap, mid-line; the door marks every chunk
    # after the first as continuing, and the join adds nothing between them.
    whole = "line one\nline two is long" + "x" * 50 + "\nline three"
    chunks = [whole[:8], whole[8:40], whole[40:]]
    fold = _post_fold([(chunks[0], False), (chunks[1], True), (chunks[2], True)])
    assert fold.shown == whole


def test_a_post_that_already_breaks_gets_no_extra_line() -> None:
    fold = _post_fold([("first\n", False), ("second", False), ("\nthird", False)])
    assert fold.shown == "first\nsecond\nthird"


def test_lifting_still_reads_the_shown_posts_as_the_text() -> None:
    # harness._lift_posts lifts posts only when the text is their join; the
    # breaks ride inside the posts, so it still is.
    fold = _post_fold([("⏳ waiting on the child", False), ("the answer", False)])
    assert harness._lift_posts(fold.shown, fold.shown_posts, {0}) == "the answer"


def test_inject_task_submit_sends_memory_scope_only_when_set(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, dict[str, Any]]] = []

    def fake_request(url: str, timeout: float, token: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        assert payload is not None
        captured.append((url, dict(payload)))
        return {"conversation": "inject:c", "taskId": "task-1"}

    monkeypatch.setattr(inject, "_request", fake_request)

    scoped = inject.InjectTask(
        base_url="http://127.0.0.1:9999",
        conversation="c-scoped",
        prompt="hello",
        token="tok",
        memory_scope="mc-0123456789ab",
    )
    assert scoped.submit() == "task-1"
    assert captured[-1][0] == "http://127.0.0.1:9999/inject"
    assert captured[-1][1][inject.MEMORY_SCOPE_FIELD] == "mc-0123456789ab"

    plain = inject.InjectTask(
        base_url="http://127.0.0.1:9999",
        conversation="c-plain",
        prompt="hello",
        token="tok",
    )
    assert plain.submit() == "task-1"
    assert inject.MEMORY_SCOPE_FIELD not in captured[-1][1]


def test_reset_inject_memory_posts_to_reset_route(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, float, str, dict[str, Any] | None]] = []

    def fake_request(url: str, timeout: float, token: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        captured.append((url, timeout, token, payload))
        return {"ok": True, "deleted": 2}

    monkeypatch.setattr(inject, "_request", fake_request)

    res = inject.reset_inject_memory(
        "http://127.0.0.1:9999/",
        "tok-123",
        author="eval-user-a",
        memory_scope="mc-abcdef012345",
    )
    assert res == {"ok": True, "deleted": 2}
    assert captured[-1] == (
        "http://127.0.0.1:9999/memory/reset",
        inject.MEMORY_RESET_TIMEOUT_SECONDS,
        "tok-123",
        {"author": "eval-user-a", "memoryScope": "mc-abcdef012345"},
    )

    inject.reset_inject_memory("http://127.0.0.1:9999", "tok-123", author="devops-bench")
    assert captured[-1][3] == {"author": "devops-bench"}
